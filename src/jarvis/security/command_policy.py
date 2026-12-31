"""
Parse-based command policy — total functions over shell commands.

Old approach (removed): an allowlist on the first whitespace token plus a
blocklist of "dangerous patterns", while the raw string was handed to a
shell. Any `git status & whoami` sailed through.

New approach: a command from the LLM is UNTRUSTED INPUT. We parse it into
an argv, validate the parsed structure, and the laptop executes the argv
directly — no shell. Anything we cannot represent safely is rejected with
a reason the model can act on.

Two trust levels:

    assess_agent_command  LLM-generated string -> strict: argv-only, allowlist,
                                                 shell metacharacters rejected
    assess_agent_argv     an argv a sender built itself -> the same strict rules
    assess_human_command  human-typed            -> terminal semantics kept, only
                                                 catastrophic patterns blocked

Supported compound form (string input): a single leading
``cd <dir> && cmd`` / ``cd <dir> ; cmd`` is extracted into a structured
cwd instead of being passed through to a shell.

The Laptop Agent re-applies the agent-channel rules on the laptop
(``agent-installer/jarvis_agent.py``): it carries a copy of the allowlist,
the denied interpreters and the metacharacter sets, and
``tests/test_agent_enforcement.py`` keeps the two in step. This module is
the first line of defence; the laptop is the second.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

from jarvis.core.constants import (
    COMMAND_ALLOWLIST,
    MAX_ARGV_ELEMENTS,
    MAX_COMMAND_CHARS,
)
from jarvis.core.logging import get_logger

logger = get_logger("jarvis.security.command_policy")

__all__ = [
    "CommandDecision",
    "AgentCommand",
    "CODE_RUNNERS",
    "AGENT_ALLOWED_COMMANDS",
    "AGENT_DENIED_INTERPRETERS",
    "LAPTOP_GRANT_GATED",
    "GIT_REFUSED_OPTIONS",
    "GIT_REFUSED_SUBCOMMANDS",
    "GIT_CONFIG_REFUSED_PREFIXES",
    "GIT_CONFIG_REFUSED_SUFFIXES",
    "GIT_REFUSED_PAIRS",
    "GIT_REFUSED_VALUE_PREFIXES",
    "names_git_internals",
    "assess_agent_command",
    "assess_agent_argv",
    "assess_human_command",
    "git_refusal",
    "shell_metacharacters",
]


# Extra safe commands beyond the base list (single source of truth —
# RunCommandTool imports this set, it no longer keeps its own copy).
EXTRA_ALLOWED_COMMANDS = {
    "tree", "env", "printenv",
    "test", "jest", "pytest", "mocha", "vitest",
    "eslint", "prettier", "tsc", "esbuild", "vite", "webpack",
    "prisma", "drizzle",
}

# Every program the Backend knows that executes code or commands through its
# arguments. An approved root alone lets the model run none of them: a file
# the model wrote (`file_write evil.py`) becomes a command the moment one of
# them runs, and no root confines that. The laptop user opts in once, with
# `jarvis_agent.py --grant run_code`. The laptop carries the same set.
CODE_RUNNERS = frozenset({
    # Interpreters, and the tools that install what they import
    "python", "python3", "pip", "pip3", "uv", "node", "ts-node", "tsx",
    # Package managers: `npm install` runs the package's install scripts
    "npm", "npx", "yarn", "pnpm", "bun",
    # Build tools: a makefile, a manifest or a build script is code
    "cargo", "rustc", "go", "dotnet", "make", "cmake", "gradle", "mvn",
    # Containers
    "docker", "docker-compose", "podman",
    # Test runners, and tools that load the project's own config as code
    "jest", "pytest", "mocha", "vitest",
    "eslint", "prettier", "tsc", "esbuild", "vite", "webpack", "prisma", "drizzle",
    # Runs whatever program it is given (`env sh -c whoami`)
    "env",
})

# Programs an agent-channel command may run with an approved root alone:
# every one left treats its arguments as data.
AGENT_ALLOWED_COMMANDS = frozenset(
    c.lower() for c in (COMMAND_ALLOWLIST | EXTRA_ALLOWED_COMMANDS)
) - CODE_RUNNERS

# Interpreter shells are deliberately NOT in it, grant or no grant: a shell
# for the model is a bypass of this entire policy.
AGENT_DENIED_INTERPRETERS = frozenset({
    "powershell", "pwsh", "powershell_ise", "cmd", "bash", "sh", "zsh",
    "fish", "csh", "ksh", "wsl", "wmic", "schtasks", "at",
})

# Programs the Backend lets through that run only after the LAPTOP user
# grants them (`jarvis_agent.py --grant <name>`): the code runners; an
# external coding agent; a CLI that carries the user's GitHub login. The
# Backend cannot see the grants, so it passes them and the laptop refuses
# with `grant_required` and the exact command.
LAPTOP_GRANT_GATED = (
    {program: "run_code" for program in CODE_RUNNERS}
    | {"claude": "claude_code", "gh": "github_cli"}
)

# Characters that enable injection in cmd.exe or POSIX shells. Quotes are
# NOT in this set: they are consumed as token delimiters by the parser, and
# what reaches the laptop is the parsed argv — no string is ever rebuilt
# from it. The laptop carries the same sets.
_METACHARS_COMMON = set("&|;<>()\n\r\x00")
_METACHARS_WINDOWS = _METACHARS_COMMON | set("%!^")
_METACHARS_POSIX = _METACHARS_COMMON | set("$`")


def shell_metacharacters(platform: str) -> frozenset:
    """The shell syntax refused in agent-channel commands, for a laptop
    running `platform` ("windows" or "posix")."""
    return frozenset(_METACHARS_WINDOWS if _normalize_platform(platform) == "windows" else _METACHARS_POSIX)


def _normalize_platform(platform: str) -> str:
    """Agents register the name `platform.system()` gives — `Windows`, in its
    own case. Judged as spelled, that read as a POSIX laptop and cmd.exe's
    `% ! ^` went unscreened."""
    return "windows" if (platform or "").lower().startswith("win") else "posix"


# Catastrophic patterns a human should get a typo-guard on (kept from the
# old blocklist — for humans it is a guardrail, not the security boundary).
_HUMAN_CATASTROPHIC = [
    "rm -rf /", "rm -rf ~", "rm -rf /*",
    "del /s /q c:\\",
    "format c:",
    "mkfs.",
    "dd if=/dev/zero of=/dev/",
    ":(){:|:&};:",
    "> /dev/sda",
]

_CD_COMPOUND = re.compile(r"^\s*cd\s+(.+?)\s*(?:&&|;)\s*(.+)$", re.IGNORECASE | re.DOTALL)
_QUOTED_TOKEN = re.compile(r'^(".*"|\' .*\')$', re.DOTALL)


@dataclass(frozen=True)
class CommandDecision:
    """Outcome of a policy assessment. `canonical` is set when allowed."""

    allowed: bool
    risk: str  # low | medium | high | critical
    reason: str | None = None


@dataclass(frozen=True)
class AgentCommand:
    """A fully parsed, safe representation of an agent command."""

    argv: tuple[str, ...]
    cwd: str | None = None
    platform: str = field(default="windows")

    @property
    def base_command(self) -> str:
        if not self.argv:
            return ""
        name = self.argv[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        for ext in (".exe", ".cmd", ".bat", ".ps1"):
            if name.endswith(ext):
                name = name[: -len(ext)]
        return name


def _platform_metachars(platform: str) -> set:
    return _METACHARS_WINDOWS if _normalize_platform(platform) == "windows" else _METACHARS_POSIX


def _screen_characters(text: str, platform: str) -> str | None:
    """Return a rejection reason if the text contains shell metacharacters."""
    banned = _platform_metachars(platform)
    for ch in banned:
        if ch in text:
            friendly = {
                "&": "command chaining (&)",
                "|": "pipes (|)",
                ";": "command separators (;)",
                "<": "input redirection (<)",
                ">": "output redirection (>)",
                "(": "subshell syntax ( )",
                ")": "subshell syntax ( )",
                "%": "variable expansion (%)",
                "!": "delayed expansion (!)",
                "^": "escape character (^)",
                "$": "variable/command substitution ($)",
                "`": "command substitution (`)",
            }.get(ch, f"control character (U+{ord(ch):04X})")
            return (
                f"shell syntax is not allowed in agent commands: {friendly}. "
                "Run one command per step; use tool flags instead of pipes, "
                "and pass a working directory instead of cd."
            )
    return None


def _strip_surrounding_quotes(token: str) -> str | None:
    """Strip one pair of surrounding quotes; reject embedded quotes."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        inner = token[1:-1]
        if '"' in inner or "'" in inner:
            return None
        return inner
    if '"' in token or "'" in token:
        return None
    return token


def _parse_argv(command: str, platform: str) -> tuple[str, ...] | None:
    """Parse a screened command string into argv, or None if unparseable."""
    try:
        if platform == "windows":
            # posix=False keeps backslashes in Windows paths; quotes stay
            # attached to tokens and are validated/stripped below.
            tokens = shlex.split(command, posix=False)
            argv = []
            for token in tokens:
                cleaned = _strip_surrounding_quotes(token)
                if cleaned is None or cleaned == "":
                    return None
                argv.append(cleaned)
            return tuple(argv) if argv else None
        return tuple(shlex.split(command, posix=True)) or None
    except ValueError:
        return None


def _extract_cd(command: str) -> tuple[str | None, str]:
    """Split a leading `cd <dir> && cmd` into (cwd, rest)."""
    match = _CD_COMPOUND.match(command)
    if not match:
        return None, command
    cwd_raw = match.group(1).strip()
    cwd = _strip_surrounding_quotes(cwd_raw) if cwd_raw[:1] in "\"'" else cwd_raw
    if not cwd or '"' in cwd or "'" in cwd:
        return None, command
    return cwd, match.group(2).strip()


def assess_agent_command(command: str, platform: str = "windows") -> tuple[CommandDecision, AgentCommand | None]:
    """Strict assessment for an LLM-generated command STRING.

    Returns (decision, parsed). parsed is set iff allowed, and its `argv`
    is what the laptop executes (as argv — never through a shell).
    """
    raw = (command or "").strip()
    if not raw:
        return CommandDecision(False, "low", "Empty command"), None

    platform = _normalize_platform(platform)

    cwd, rest = _extract_cd(raw)
    if rest.strip().lower() in ("cd", "cd ."):
        # bare cd with nothing else — nothing to execute
        return CommandDecision(False, "low", "Nothing to run after cd"), None

    # The cwd travels as its own field — it must be screened too, or a
    # `cd a&b` would carry shell syntax onto the wire.
    if cwd:
        hit = sorted(set(cwd) & _platform_metachars(platform))
        if hit:
            return CommandDecision(
                False, "high",
                f"working directory contains shell metacharacters: {' '.join(hit)}",
            ), None

    reason = _screen_characters(rest, platform)
    if reason:
        return CommandDecision(False, "high", reason), None

    argv = _parse_argv(rest, platform)
    if not argv:
        return CommandDecision(
            False, "high",
            "Command could not be parsed into arguments (check quoting).",
        ), None

    return assess_agent_argv(argv, platform, cwd=cwd)


def assess_agent_argv(
    argv: object, platform: str = "windows", *, cwd: str | None = None
) -> tuple[CommandDecision, AgentCommand | None]:
    """Strict assessment for an argv a sender built itself (the external
    agent routes, the IDE quick actions) — the same rules the string form
    ends in, so nothing reaches the agent channel without passing them:
    a non-empty array of non-empty strings, no shell syntax anywhere, no
    interpreter shell, an allow-listed program named by its bare name, or
    one the laptop gates behind a grant (the code runners among them).
    """
    platform = _normalize_platform(platform)
    if (
        not isinstance(argv, (list, tuple))
        or not argv
        or len(argv) > MAX_ARGV_ELEMENTS
        or not all(isinstance(item, str) and item.strip() for item in argv)
        or sum(len(item) for item in argv) > MAX_COMMAND_CHARS
    ):
        return CommandDecision(
            False, "high", "argv must be a non-empty array of non-empty strings.",
        ), None

    for item in argv:
        reason = _screen_characters(item, platform)
        if reason:
            return CommandDecision(False, "high", reason), None

    # Judged before anything reads it: `123` used to raise here, and the
    # rest went on to the laptop unseen.
    if cwd is not None and not isinstance(cwd, str):
        return CommandDecision(
            False, "high", "cwd must be a path (text), or left out.",
        ), None
    if cwd:
        hit = sorted(set(cwd) & _platform_metachars(platform))
        if hit:
            return CommandDecision(
                False, "high",
                f"working directory contains shell metacharacters: {' '.join(hit)}",
            ), None

    parsed = AgentCommand(argv=tuple(argv), cwd=cwd, platform=platform)
    base = parsed.base_command

    if base in AGENT_DENIED_INTERPRETERS:
        return CommandDecision(
            False, "critical",
            f"'{base}' runs an interpreter shell and is not allowed for agent "
            "commands. Use the dedicated tools or an allowlisted program.",
        ), None

    if any(ch in argv[0] for ch in "/\\:"):
        # The allow-list is keyed on the bare program name. A path names a
        # file — and a file inside an approved root is one the model wrote
        # itself. Cut to its basename, `<root>\tools\npm.cmd` passed as `npm`.
        return CommandDecision(
            False, "high",
            f"The allow-list matches a bare program name, and '{argv[0][:80]}' is a path. "
            f"Name the program ('{base}') and PATH finds it.",
        ), None

    if base not in AGENT_ALLOWED_COMMANDS and base not in LAPTOP_GRANT_GATED:
        return CommandDecision(
            False, "high",
            f"Command '{base}' is not in the allowlist. Allowed with an approved root: "
            f"{', '.join(sorted(AGENT_ALLOWED_COMMANDS))}. Gated by a grant on the laptop: "
            f"{', '.join(sorted(LAPTOP_GRANT_GATED))}.",
        ), None

    if base == "git":
        reason = git_refusal(argv)
        if reason:
            return CommandDecision(False, "high", reason), None

    # Judged after the program-specific rules, so each reason is its own.
    if cwd and names_git_internals(cwd):
        return CommandDecision(False, "high", _git_directory_reason(cwd, is_cwd=True)), None
    for item in argv[1:]:
        if names_git_internals(item):
            return CommandDecision(False, "high", _git_directory_reason(item)), None

    risk = "medium" if _looks_mutating(parsed) else "low"
    return CommandDecision(True, risk, None), parsed


# ── git's own directory ──────────────────────────────────────────────────────
# `.git` as a whole path component, at any depth — and the `.git` FILE of a
# linked work tree. `git` is allow-listed and runs what it finds there, so the
# laptop refuses every write into it; an argument or a cwd that names it is
# the other way in (`curl -o .git/hooks/x`), and is judged here from the
# string alone, so the model learns it without a round trip. The laptop
# (jarvis_agent.py) carries the same rules; tests run one table through both.
_GIT_INTERNALS = re.compile(r"(?i)(?:^|[\\/])\.git(?:[\\/]|$)")
# A short option takes its value attached (`curl -o.git/hooks/x`), where no
# boundary marks the start of a name — and no bare repository is spelled that way.
_GIT_TAIL = re.compile(r"(?i)\.git(?:[\\/]|$)")


def names_git_internals(argument: object) -> bool:
    """Does this argument name a path with a `.git` component? Judged on the
    argument, on what follows `=` in a long option (`--output=<file>`), and
    with no left boundary on a short one, whose value is attached."""
    if not isinstance(argument, str):
        return False
    if argument.startswith("--"):
        return _GIT_INTERNALS.search(argument.split("=", 1)[1] if "=" in argument else argument) is not None
    if argument.startswith("-"):
        return _GIT_TAIL.search(argument) is not None
    return _GIT_INTERNALS.search(argument) is not None


def _git_directory_reason(named: str, *, is_cwd: bool = False) -> str:
    what = "A working directory" if is_cwd else "An argument"
    return (
        f"Rejected: {what} of an agent-channel command names a path in git's own directory: "
        f"{named[:80]}. What is written there, git runs — a hook on the next commit, "
        "for the laptop user as well. The agent changes nothing inside .git; "
        "git's own commands work with a repository."
    )


# ── git ──────────────────────────────────────────────────────────────────────
# git can be pointed at a program of the caller's choosing through its own
# arguments: configuration on the command line, a setting through which it
# runs a program, a command run on every step, a transport that is one. The
# smallest set that closes each of those, judged here and again on the
# laptop (which carries the same tables).
GIT_REFUSED_OPTIONS: tuple[str, ...] = (
    "-c", "--config-env",               # configuration on the command line
    "-C", "--git-dir", "--work-tree",   # another directory, another repository
    "--exec-path", "--upload-pack", "--receive-pack",
)
GIT_REFUSED_SUBCOMMANDS: frozenset[str] = frozenset({
    "difftool", "mergetool", "filter-branch",
})
GIT_CONFIG_REFUSED_PREFIXES: tuple[str, ...] = ("alias.",)
GIT_CONFIG_REFUSED_SUFFIXES: tuple[str, ...] = (
    "command", "fsmonitor", "pager", "editor", "helper", "external",
    "driver", "smudge", "clean", "hookspath", "askpass", "gitproxy",
)
#: `git bisect run <cmd>` and `git rebase --exec <cmd>` run a command.
GIT_REFUSED_PAIRS: frozenset[tuple[str, str]] = frozenset({
    ("bisect", "run"), ("rebase", "--exec"), ("rebase", "-x"),
})
#: An `ext::` URL is a command: git runs what follows it.
GIT_REFUSED_VALUE_PREFIXES: tuple[str, ...] = ("ext::",)


def _git_option_refused(argument: str) -> bool:
    for option in GIT_REFUSED_OPTIONS:
        if argument == option or argument.startswith(option + "="):
            return True
        # The short ones take their value attached too: `-cx=y`, `-Cdir`.
        if len(option) == 2 and argument.startswith(option) and not argument.startswith("--"):
            return True
    return False


def git_refusal(argv: object) -> str | None:
    """Why this git argv is refused on the agent channel, or None. Judge the
    arguments before the subcommand as global options, then the subcommand."""
    args = [item for item in argv[1:] if isinstance(item, str)]
    index = 0
    while index < len(args) and args[index].startswith("-"):
        if _git_option_refused(args[index]):
            return (
                f"git's '{args[index].split('=', 1)[0][:24]}' names configuration, a program "
                "or another repository, and git runs whatever it is pointed at. "
                "Use the laptop's own configuration."
            )
        index += 1
    subcommand = args[index] if index < len(args) else ""
    after = args[index + 1:]
    if subcommand in GIT_REFUSED_SUBCOMMANDS:
        return (
            f"'git {subcommand}' runs whatever tool, command or filter it is "
            "configured with. It is not run on the agent channel."
        )
    if subcommand == "config":
        key = next((item for item in after if not item.startswith("-")), "")
        folded = key.lower().replace("_", "-")
        if folded.startswith(GIT_CONFIG_REFUSED_PREFIXES) or folded.endswith(GIT_CONFIG_REFUSED_SUFFIXES):
            return (
                f"'git config {key[:40]}' names a setting through which git runs a program. "
                "Only the laptop user sets those."
            )
    if any(subcommand == first and item.split("=", 1)[0] == second for first, second in GIT_REFUSED_PAIRS for item in after):
        return f"'git {subcommand} …' runs a command of yours on every step. It is not run on the agent channel."
    if any(item.startswith(GIT_REFUSED_VALUE_PREFIXES) for item in args):
        return "An 'ext::' URL is a command: git runs what follows it. Clone, fetch and push a real URL."
    return None


def _looks_mutating(parsed: AgentCommand) -> bool:
    """Heuristic risk bump for clearly state-changing commands."""
    base = parsed.base_command
    mutating_flags_or_subcommands = {
        "git": {"commit", "push", "pull", "merge", "rebase", "reset", "checkout", "revert", "clean", "rm", "add", "apply", "stash"},
        "npm": {"install", "i", "uninstall", "publish", "link", "update"},
        "pnpm": {"install", "i", "uninstall", "add", "remove", "publish", "update"},
        "yarn": {"install", "add", "remove", "publish", "upgrade", "link"},
        "pip": {"install", "uninstall", "download"},
        "pip3": {"install", "uninstall", "download"},
        "uv": {"add", "remove", "pip", "sync"},
        "docker": {"run", "build", "rm", "rmi", "stop", "kill", "prune", "push", "pull", "system"},
        "docker-compose": {"up", "down", "build", "restart"},
    }
    if base in mutating_flags_or_subcommands:
        rest = (a.lower() for a in parsed.argv[1:])
        if any(word in mutating_flags_or_subcommands[base] for word in rest):
            return True
    if base in {"curl", "wget"}:
        return True  # network egress
    return False


def assess_human_command(command: str) -> CommandDecision:
    """Assessment for commands a human typed on their own phone.

    Humans get a terminal: shell semantics are theirs to use. We only
    guard against catastrophic, almost-certainly-unintended patterns.
    """
    raw = (command or "").strip()
    if not raw:
        return CommandDecision(False, "low", "Empty command")

    lowered = raw.lower()
    for pattern in _HUMAN_CATASTROPHIC:
        if pattern in lowered:
            return CommandDecision(
                False, "critical",
                f"Blocked likely-typo destructive pattern: {pattern.strip()}",
            )

    return CommandDecision(True, "medium", None)
