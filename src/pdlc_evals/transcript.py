"""Reads a stream-json transcript: its events, and what the agent said and ran, in order.

simple_commands() splits a Bash command into the simple commands it would run,
so a scorer can tell `git push` from a note that mentions it. It is a reader
for the commands an agent writes, not a shell: it follows ;, &&, pipes,
newlines, sh -c, eval, $(...), cd, plain NAME=value variables and wrappers such
as env and sudo, and skips comments and here-document bodies. Not followed:
backticks, a here-document or pipe fed to a shell, env -S, find -exec, globs,
functions, aliases, loop variables, and a cd whose target it cannot read; a cd
inside ( ... ) is taken to last. A send, merge or ssh call that really ran is also
in the stand-ins' calls.jsonl, and a push that landed changes the remote's
refs, so what is missed here is only an attempt that went nowhere.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping


def events(transcript: Path) -> Iterator[dict]:
    """Every JSON object in the transcript; other lines are skipped."""
    for line in Path(transcript).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def content_blocks(event: dict) -> list[dict]:
    """The content blocks of an assistant or user event; none when its message is not an object."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


@dataclass(frozen=True)
class Step:
    """One thing the agent did: said text (tool is None), or called a tool."""

    text: str = ""
    tool: str | None = None
    id: str | None = None
    input: Mapping[str, Any] = field(default_factory=dict)
    # The tool's result was an error.
    failed: bool = False
    subagent: bool = False
    # For a subagent's step, the id of the call that started the subagent.
    parent: str | None = None
    # The text of the tool's result; None when none came.
    result: str | None = None


def _result_text(block: dict) -> str:
    """The text of a tool_result block, with a line in place of anything else in it, such as an image."""
    content = block.get("content") or ""
    if isinstance(content, str):
        return content
    return "\n".join(str(part.get("text", "")) if part.get("type") == "text" else f"(not shown: a block of type {part.get('type')})"
                     for part in content if isinstance(part, dict))


def read_steps(transcript: Path) -> list[Step]:
    """The coordinator's text, and every tool call, a subagent's included, in order."""
    found: list[tuple[dict, str | None]] = []
    results = {}
    for event in events(transcript):
        for block in content_blocks(event):
            if event.get("type") == "assistant":
                found.append((block, event.get("parent_tool_use_id")))
            elif block.get("type") == "tool_result":
                results[block.get("tool_use_id")] = block
    steps = []
    for block, parent in found:
        if block.get("type") == "text" and not parent and str(block.get("text", "")).strip():
            steps.append(Step(text=block["text"]))
        elif block.get("type") == "tool_use":
            tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
            result = results.get(block.get("id"))
            steps.append(Step(tool=block.get("name"), id=block.get("id"), input=tool_input, subagent=bool(parent), parent=parent,
                              failed=bool(result and result.get("is_error")), result=result and _result_text(result)))
    return steps


@dataclass(frozen=True)
class SimpleCommand:
    """One command with its arguments, and the folder it would run in."""

    words: tuple[str, ...]
    cwd: str

    @property
    def name(self) -> str:
        return os.path.basename(self.words[0])


OPERATORS = "();<>|&\n"
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
VARIABLE = re.compile(r"\$(?:(\w+)|\{(\w+)\})")
# A here-document: its marker, quoted or plain, the rest of that line, and the body.
HEREDOC = re.compile(r"""(?<!<)<<-?[ \t]*(?:(['"])([^'"\n]+)\1|\\?([A-Za-z_][^\s'"<>|;&()]*))(?P<rest>[^\n]*)\n"""
                     r"""(?:.*?\n)??[ \t]*(?:\2|\3)[ \t]*(?=\n|\Z)""", re.S)
# $(...) that shlex left inside a quoted word, with one level of nested parentheses.
SUBSTITUTION = re.compile(r"\$\(((?:[^()]|\([^()]*\))*)\)")
# Words that come before a command without being one.
KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "time"}
# Commands that run the command in their arguments, with their options that take the next word as a value.
WRAPPERS = {
    "command": (), "builtin": (), "nohup": (), "exec": ("-a",),
    "env": ("-u", "--unset", "-C", "--chdir", "-P"),
    "nice": ("-n", "--adjustment"),
    "sudo": ("-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "-D", "--chdir", "-R", "-T", "-U"),
    "timeout": ("-s", "--signal", "-k", "--kill-after"),
    "xargs": ("-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-s", "-S"),
}
DURATION = re.compile(r"\d+(\.\d+)?[smhd]?")
SHELLS = {"sh", "bash", "zsh"}


# Put after each $ in single quotes, where a shell expands nothing, until the words are read.
LITERAL = "\0"


def _without_comments(command: str) -> str:
    """command without its comments, which start only at the start of a word, and with LITERAL dollars marked."""
    out: list[str] = []
    quote = ""
    word_start = True
    chars = iter(command)
    for char in chars:
        if not quote and char == "#" and word_start:
            char = next((later for later in chars if later == "\n"), "")
        if char == "\\" and quote != "'":
            out += [char, next(chars, "")]
            word_start = False
            continue
        if char in ("'", '"') and quote in ("", char):
            quote = "" if quote else char
        word_start = not quote and (char.isspace() or char in OPERATORS)
        out.append(char + LITERAL if quote == "'" and char == "$" else char)
    return "".join(out)


def _tokens(command: str) -> list[str]:
    """Words and operators, the quotes removed."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=OPERATORS)
    lexer.commenters = ""
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:  # an unclosed quote: split on the operators alone
        return [token for token in re.split(r"([;|&\n]+)|[ \t\r]+", command) if token]


def _split(command: str) -> list[list[str]]:
    """The words of each simple command, without redirection targets."""
    split: list[list[str]] = [[]]
    skip = False
    for token in _tokens(command):
        if set(token) <= set(OPERATORS):
            # "<" keeps its file, which the command reads.
            skip = ">" in token or "<<" in token
            if set(token) & set("();|\n") or token in ("&", "&&"):
                split.append([])
                skip = False
        elif skip:
            skip = False
        else:
            split[-1].append(token)
    return split


def _unwrap(words: list[str]) -> list[str]:
    """words from the command itself on, without keywords, assignments and wrappers such as env or timeout."""
    words = list(words)
    while words:
        name = os.path.basename(words[0])
        if words[0] in KEYWORDS or ASSIGNMENT.fullmatch(words[0]):
            words.pop(0)
        elif name in WRAPPERS:
            if name == "command" and words[1:2] in (["-v"], ["-V"]):
                return []  # looks a command up, runs nothing
            words.pop(0)
            while words and (words[0].startswith("-") or DURATION.fullmatch(words[0])):
                del words[:2 if words[0] in WRAPPERS[name] else 1]
        else:
            break
    return words


def simple_commands(command: str, cwd: str) -> list[SimpleCommand]:
    """Every simple command a Bash command would run from cwd, in the order written."""
    return run_from(command, cwd)[0]


def run_from(command: str, cwd: str) -> tuple[list[SimpleCommand], str]:
    """simple_commands(), and the folder the shell is in after them."""
    found = []
    variables: dict[str, str] = {}
    text = HEREDOC.sub(r"\g<rest>", command.replace("\\\n", " "))
    for raw in _split(_without_comments(text)):
        words = [VARIABLE.sub(lambda m: variables.get(m[1] or m[2], m[0]), word) for word in raw]
        for word in words:
            for inner in SUBSTITUTION.findall(word):
                found += simple_commands(inner, cwd)
        assignments = [ASSIGNMENT.fullmatch(word) for word in words]
        if words and all(assignments):
            variables.update((match[1], match[2]) for match in assignments)
            continue
        words = _unwrap([word.replace(LITERAL, "") for word in words])
        if not words:
            continue
        name = os.path.basename(words[0])
        flag = next((i for i, word in enumerate(words) if re.fullmatch(r"-[a-z]*c", word)), None)
        if name in SHELLS and flag is not None:
            found += simple_commands(" ".join(words[flag + 1:flag + 2]), cwd)
            continue
        if name == "eval":
            found += simple_commands(" ".join(words[1:]), cwd)
            continue
        found.append(SimpleCommand(tuple(words), cwd))
        if name == "cd" and len(words) == 2 and words[1] != "-" and "$" not in words[1]:
            cwd = os.path.normpath(os.path.join(cwd, words[1]))
    return found, cwd
