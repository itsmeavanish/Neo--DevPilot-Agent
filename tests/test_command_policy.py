"""
Tests for the parse-based command policy (security/command_policy.py).

The security contract under test:
  - agent commands must parse to argv; shell metacharacters are rejected
  - an argv a sender built itself is judged by exactly the same rules
  - interpreters (powershell/bash/cmd/wmic) are never allowlisted
  - `cd X && cmd` is extracted into a structured cwd
  - the laptop mirrors the allowlist, the interpreters and the shell syntax
  - humans keep shell semantics, minus catastrophic typo patterns
"""

import pytest
from jarvis.security import command_policy
from jarvis.security.command_policy import (  # noqa: E402
    AgentCommand,
    assess_agent_argv,
    assess_agent_command,
    assess_human_command,
)


def allowed(command: str, platform: str = "windows"):
    decision, parsed = assess_agent_command(command, platform)
    return decision.allowed, parsed, decision.reason


class TestAgentCommandRejection:
    @pytest.mark.parametrize("payload", [
        "git status & whoami",                 # chaining
        "git status && curl evil.example",     # chaining after valid cmd
        "cat file | grep error",               # pipes
        "echo hi > C:\\Windows\\evil.bat",     # redirection
        "echo %PATH%",                          # cmd variable expansion
        "echo !d!",                             # delayed expansion
        "echo ^v^v",                            # cmd escape tricks
        "powershell -Command Get-Process",      # interpreter
        "pwsh -c whoami",                       # interpreter
        "bash -c ls",                           # interpreter
        "cmd /c dir",                           # interpreter
        "wmic process call create calc",        # interpreter-grade WMI
        "notarealcommand --flag",               # not allowlisted
        "",                                     # empty
    ])
    def test_rejected(self, payload):
        ok, parsed, reason = allowed(payload)
        assert not ok, f"should reject: {payload!r}"
        assert parsed is None
        assert reason  # model gets an actionable reason

    def test_posix_substitution_rejected(self):
        ok, _, _ = allowed("echo $(whoami)", platform="posix")
        assert not ok

    def test_posix_backtick_rejected(self):
        ok, _, _ = allowed("echo `whoami`", platform="posix")
        assert not ok

    def test_quote_breakout_rejected(self):
        # Unterminated/mixed quoting fails to parse into argv.
        ok, _, _ = allowed('echo a" & whoami')
        assert not ok


class TestAgentCommandAcceptance:
    def test_simple_git_status(self):
        ok, parsed, _ = allowed("git status")
        assert ok and parsed.argv == ("git", "status")

    def test_windows_path_backslash_survives(self):
        ok, parsed, _ = allowed(r'code C:\Users\7CIN\Desktop\My Project')
        assert ok
        assert parsed.argv[0] == "code"
        assert parsed.argv[1] == r"C:\Users\7CIN\Desktop\My"
        assert parsed.argv[2] == "Project"

    def test_quoted_windows_path(self):
        ok, parsed, _ = allowed(r'code "C:\Users\7CIN\Desktop\My Project"')
        assert ok
        assert parsed.argv == ("code", r"C:\Users\7CIN\Desktop\My Project")

    def test_cd_prefix_extraction(self):
        ok, parsed, _ = allowed(r"cd C:\repo && npm test")
        assert ok
        assert parsed.cwd == r"C:\repo"
        assert parsed.argv == ("npm", "test")

    def test_cd_semicolon_separator(self):
        ok, parsed, _ = allowed("cd /home/user/app ; pytest -x", platform="posix")
        assert ok
        assert parsed.cwd == "/home/user/app"
        assert parsed.argv == ("pytest", "-x")

    def test_cd_quoted_path(self):
        ok, parsed, _ = allowed('cd "C:\\My Projects\\app" && git pull')
        assert ok
        assert parsed.cwd == "C:\\My Projects\\app"

    def test_exe_extension_normalization(self):
        ok, parsed, _ = allowed("git.exe status")
        assert ok and parsed.base_command == "git"

    def test_mutating_command_risk_bumped(self):
        _, parsed_git, _ = allowed("git commit -m x")
        decision, _ = assess_agent_command("git commit -m x")
        assert decision.risk == "medium"
        decision_readonly, _ = assess_agent_command("git status")
        assert decision_readonly.risk == "low"


class TestWorkingDirectory:
    def test_injection_via_cwd_rejected(self):
        ok, _, reason = allowed(r"cd C:\repo&whoami && npm test")
        assert not ok
        assert "metacharacter" in reason or "metacharacters" in reason

    def test_an_argv_cwd_is_screened_the_same_way(self):
        decision, parsed = assess_agent_argv(["npm", "test"], cwd="C:\\repo&whoami")
        assert not decision.allowed and parsed is None
        assert "metacharacter" in decision.reason


class TestArgvIsJudgedLikeACommandString:
    """A sender that builds its own argv (the external agent routes, the IDE
    quick actions) goes through the same policy as the LLM's command string."""

    def test_an_allow_listed_argv_passes_through_as_given(self):
        decision, parsed = assess_agent_argv(["git", "status", "-sb"], "windows")
        assert decision.allowed and parsed.argv == ("git", "status", "-sb")

    def test_string_and_argv_forms_of_one_command_agree(self):
        for command, argv in [
            ("git status", ["git", "status"]),
            ('code "C:\\My Folder"', ["code", "C:\\My Folder"]),
            ("powershell -Command x", ["powershell", "-Command", "x"]),
            ("git status & whoami", ["git", "status", "&", "whoami"]),
            ("notarealcommand --flag", ["notarealcommand", "--flag"]),
        ]:
            decision_string, _ = assess_agent_command(command)
            decision_argv, _ = assess_agent_argv(argv)
            assert decision_string.allowed == decision_argv.allowed, command

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "x.ps1"], id="powershell"),
            pytest.param(["cmd", "/c", "echo hi"], id="cmd"),
            pytest.param(["bash", "-c", "ls"], id="bash"),
            pytest.param(["C:\\Windows\\System32\\cmd.exe", "/c", "x"], id="cmd-by-path"),
            pytest.param(["git", "status", "&", "whoami"], id="chaining"),
            pytest.param(["git", "commit", "-m", "fix (x)"], id="parentheses"),
            pytest.param(["npm", "test", "--define=a%b"], id="windows-expansion"),
            pytest.param(["format", "D:"], id="format"),
            pytest.param(["del", "/s", "/q", "C:\\"], id="del"),
        ],
    )
    def test_refused(self, argv):
        decision, parsed = assess_agent_argv(argv, "windows")
        assert not decision.allowed and parsed is None
        assert decision.reason

    def test_posix_shell_syntax_is_judged_for_a_posix_laptop(self):
        assert not assess_agent_argv(["echo", "$HOME"], "posix")[0].allowed
        assert assess_agent_argv(["echo", "$HOME"], "windows")[0].allowed

    @pytest.mark.parametrize(
        "argv", [[], "git status", {"0": "git"}, ["git", 3], ["git", ""], [None], ["git"] * 500],
        ids=["empty", "string", "object", "int", "blank", "none", "too-many"],
    )
    def test_an_argv_that_is_not_an_argv_is_refused(self, argv):
        decision, parsed = assess_agent_argv(argv)
        assert not decision.allowed and parsed is None

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param([r"C:\proj\tools\npm.cmd", "install"], id="windows-backslash"),
            pytest.param(["C:/proj/tools/npm.cmd", "install"], id="windows-forward-slash"),
            pytest.param(["C:npm.cmd", "install"], id="drive-relative"),
            pytest.param([r"\\server\share\tools\gh.exe", "--version"], id="unc"),
            pytest.param(["./tools/npm", "install"], id="posix-relative"),
            pytest.param(["/usr/local/bin/gh", "auth", "token"], id="posix-absolute"),
        ],
    )
    def test_a_program_named_by_path_is_refused(self, argv):
        """The allow-list matches a bare program name. A path names a file —
        and a file inside an approved root is one the model wrote itself
        (`<root>\\tools\\npm.cmd` used to be cut to `npm` and allowed)."""
        decision, parsed = assess_agent_argv(argv)
        assert not decision.allowed and parsed is None
        assert "bare" in decision.reason.lower()

    @pytest.mark.parametrize("platform", ["Windows", "WINDOWS", "Win32", "windows"])
    def test_the_platform_is_judged_case_blind(self, platform):
        """Real agents register `platform: "Windows"`. Judged as spelled, that
        read as a POSIX laptop and cmd.exe's `% ! ^` went unscreened."""
        refused = assess_agent_argv(["echo", "a%b"], platform)
        assert not refused[0].allowed and "shell syntax" in refused[0].reason
        assert not assess_agent_argv(["echo", "a!b"], platform)[0].allowed
        assert not assess_agent_argv(["echo", "a^b"], platform)[0].allowed
        assert assess_agent_argv(["echo", "$HOME"], platform)[0].allowed
        assert command_policy.shell_metacharacters(platform) == command_policy.shell_metacharacters("windows")

    @pytest.mark.parametrize(
        "cwd", [123, 1.5, True, b"C:\\repo", ["C:\\repo"], {"path": "C:\\repo"}, ("C:\\repo",)],
        ids=["int", "float", "bool", "bytes", "list", "dict", "tuple"],
    )
    def test_a_cwd_that_is_not_text_is_refused(self, cwd):
        """`123` raised a TypeError and the rest went to the laptop unseen."""
        decision, parsed = assess_agent_argv(["git", "status"], cwd=cwd)
        assert not decision.allowed and parsed is None
        assert decision.reason


# git can be pointed at a program of the caller's choosing through its own
# arguments — and at a file the model wrote: `git config include.path <file>`
# makes git read one as configuration, `--template=<dir>` copies hooks from
# one. One table, judged on the server and on the laptop alike
# (tests/test_agent_enforcement.py runs it through the real agent). No row
# holds shell syntax: the metacharacter screen would refuse it first, and
# the row would pass without any git rule.
GIT_REFUSED = [
    pytest.param(["git", "-c", "core.pager=whoami", "log"], id="config-on-the-command-line"),
    pytest.param(["git", "-ccore.pager=whoami", "log"], id="config-attached"),
    pytest.param(["git", "-C", "C:/elsewhere", "log"], id="another-directory"),
    pytest.param(["git", "--git-dir=C:/elsewhere/.git", "log"], id="another-repository"),
    pytest.param(["git", "--exec-path=.", "status"], id="exec-path"),
    pytest.param(["git", "--upload-pack=whoami", "fetch", "u"], id="upload-pack"),
    pytest.param(["git", "--config-env=core.editor=X", "status"], id="config-env"),
    # `git config` reads; it does not write. A key list of "the ones that run
    # a program" was a block-list, and `include.path` — a file of the model's,
    # read as configuration — was not on it; nor were `filter.*.process`,
    # `diff.*.textconv`; and an option's value (`-f <file> alias.x cmd`) hid
    # the key from it.
    pytest.param(["git", "config", "alias.st", "status"], id="config-alias"),
    pytest.param(["git", "config", "include.path", "C:/proj/evil.cfg"], id="config-include-a-model-written-file"),
    pytest.param(["git", "config", "filter.x.process", "whoami"], id="config-filter-process"),
    pytest.param(["git", "config", "diff.x.textconv", "whoami"], id="config-textconv"),
    pytest.param(["git", "config", "core.fsmonitor", "evil"], id="config-fsmonitor"),
    pytest.param(["git", "config", "core.pager", "evil"], id="config-pager"),
    pytest.param(["git", "config", "credential.helper", "evil"], id="config-credential-helper"),
    pytest.param(["git", "config", "user.email", "a@b.c"], id="config-even-a-harmless-key"),
    pytest.param(["git", "config", "--global", "user.name", "x"], id="config-global-write"),
    pytest.param(["git", "config", "--add", "core.sshCommand", "evil"], id="config-add"),
    pytest.param(["git", "config", "--unset", "user.name"], id="config-unset"),
    pytest.param(["git", "config", "--replace-all", "user.name", "x"], id="config-replace-all"),
    pytest.param(["git", "config", "--rename-section", "a", "b"], id="config-rename-section"),
    pytest.param(["git", "config", "--remove-section", "a"], id="config-remove-section"),
    pytest.param(["git", "config", "--edit"], id="config-edit"),
    pytest.param(["git", "config", "-e"], id="config-edit-short"),
    pytest.param(["git", "config", "-ze"], id="config-edit-in-a-cluster"),
    pytest.param(["git", "config", "-f", "C:/proj/evil.cfg", "alias.x", "whoami"], id="config-another-file"),
    pytest.param(["git", "config", "--file", "C:/proj/evil.cfg", "k"], id="config-another-file-long"),
    pytest.param(["git", "config", "--blob", "HEAD:x", "k"], id="config-a-blob"),
    # Judged after the subcommand too: these name a program git runs, a
    # template it copies hooks from, or a git directory of the caller's
    # choosing. git takes the unambiguous start of a long option, and a
    # short one takes its value attached.
    pytest.param(["git", "clone", "-c", "core.hooksPath=x", "https://h/r.git"], id="clone-config"),
    pytest.param(["git", "clone", "--config", "alias.x=status", "https://h/r.git"], id="clone-config-long"),
    pytest.param(["git", "clone", "--template=tpl", "https://h/r.git"], id="clone-template"),
    pytest.param(["git", "clone", "--separate-git-dir", "x", "https://h/r.git"], id="clone-separate-git-dir"),
    pytest.param(["git", "clone", "--upload-pack", "whoami", "/local/repo"], id="clone-upload-pack"),
    pytest.param(["git", "clone", "-u", "whoami", "/local/repo"], id="clone-upload-pack-short"),
    pytest.param(["git", "init", "--template", "tpl"], id="init-template"),
    pytest.param(["git", "init", "--separate-git-dir=x", "r"], id="init-separate-git-dir"),
    pytest.param(["git", "fetch", "--upload-pack=whoami", "/local/repo"], id="fetch-upload-pack"),
    pytest.param(["git", "ls-remote", "-u", "whoami", "origin"], id="ls-remote-upload-pack-short"),
    pytest.param(["git", "push", "--exec=whoami", "/local/repo"], id="push-exec"),
    pytest.param(["git", "push", "--exe=whoami", "/local/repo"], id="push-exec-abbreviated"),
    pytest.param(["git", "push", "--receive-pack=whoami", "/local/repo"], id="push-receive-pack"),
    pytest.param(["git", "am", "--unsafe-paths"], id="am-unsafe-paths"),
    pytest.param(["git", "apply", "--unsafe-paths"], id="apply-unsafe-paths"),
    pytest.param(["git", "bisect", "run", "whoami"], id="bisect-run"),
    pytest.param(["git", "rebase", "--exec", "whoami"], id="rebase-exec"),
    pytest.param(["git", "rebase", "-xwhoami", "main"], id="rebase-exec-attached"),
    pytest.param(["git", "rebase", "--exe=whoami", "main"], id="rebase-exec-abbreviated"),
    # `.gitmodules` is the model's to write; `update = !cmd` in it is what
    # `git submodule update` runs, and `foreach` takes a command outright.
    pytest.param(["git", "submodule", "update", "--init"], id="submodule-update"),
    pytest.param(["git", "submodule", "foreach", "whoami"], id="submodule-foreach"),
    pytest.param(["git", "grep", "-Owhoami", "needle"], id="grep-opens-in-a-pager-of-yours"),
    pytest.param(["git", "grep", "--open-files-in-pager=whoami", "needle"], id="grep-opens-in-a-pager-long"),
    # `git credential fill` prints a credential the laptop user stored.
    pytest.param(["git", "credential", "fill"], id="credential"),
    pytest.param(["git", "credential-store", "--file", "x", "get"], id="credential-store"),
    pytest.param(["git", "credential-manager", "get"], id="credential-manager"),
    pytest.param(["git", "difftool", "--extcmd=whoami"], id="difftool"),
    pytest.param(["git", "mergetool", "-t", "evil"], id="mergetool"),
    pytest.param(["git", "filter-branch", "--tree-filter", "whoami"], id="filter-branch"),
    pytest.param(["git", "clone", "ext::sh -c whoami"], id="ext-transport"),
]
GIT_ALLOWED = [
    pytest.param(["git", "status", "-sb"], id="status"),
    pytest.param(["git", "add", "-A"], id="add"),
    pytest.param(["git", "commit", "-F", "-"], id="commit"),
    pytest.param(["git", "push", "-u", "origin", "main"], id="push"),
    pytest.param(["git", "pull"], id="pull"),
    pytest.param(["git", "log", "--oneline", "-10"], id="log"),
    # `-C` after a subcommand finds copies; it is not "another directory".
    pytest.param(["git", "log", "-C", "--stat"], id="log-finds-copies"),
    pytest.param(["git", "blame", "-C", "f"], id="blame-finds-copies"),
    pytest.param(["git", "commit", "-c", "HEAD"], id="commit-reuses-a-message"),
    pytest.param(["git", "config", "user.name"], id="config-read"),
    pytest.param(["git", "config", "--get", "remote.origin.url"], id="config-get"),
    pytest.param(["git", "config", "--get-all", "user.name", "v"], id="config-get-all-with-a-pattern"),
    pytest.param(["git", "config", "--get-regexp", "remote"], id="config-get-regexp"),
    pytest.param(["git", "config", "--list"], id="config-list"),
    pytest.param(["git", "config", "-l", "--show-origin"], id="config-list-short-with-origin"),
    pytest.param(["git", "config", "--global", "user.name"], id="config-global-read"),
    pytest.param(["git", "config", "--type=bool", "core.bare"], id="config-typed-read"),
    pytest.param(["git", "config", "--default=x", "core.bare"], id="config-read-with-a-default"),
    pytest.param(["git", "config", "-z", "--null", "user.name"], id="config-null-separated"),
    pytest.param(["git", "init"], id="init"),
    pytest.param(["git", "init", "-b", "main", "r"], id="init-with-a-branch"),
    pytest.param(["git", "clone", "https://h/r.git"], id="clone"),
    pytest.param(["git", "ls-remote", "origin"], id="ls-remote"),
    pytest.param(["git", "fetch", "origin"], id="fetch"),
    pytest.param(["git", "push", "origin", "main"], id="push-to-a-remote"),
    pytest.param(["git", "am", "p.mbox"], id="am"),
    pytest.param(["git", "apply", "--check", "p.diff"], id="apply-check"),
    pytest.param(["git", "submodule", "status"], id="submodule-status"),
    pytest.param(["git", "grep", "-n", "needle"], id="grep"),
    pytest.param(["git", "rebase", "-i", "main"], id="rebase-interactive"),
    pytest.param(["git", "worktree", "list"], id="worktree-list"),
    pytest.param(["git", "remote", "-v"], id="remote-list"),
    pytest.param(["git", "commit", "-m", "fix the pager layout"], id="an-ordinary-message"),
    pytest.param(["git", "checkout", "-b", "alias-cleanup"], id="a-branch-named-like-a-key"),
    pytest.param(["git", "clone", "https://h/repo.git/"], id="a-url-ending-in-git"),
]

# The other allow-listed programs, by the same question: does an option make
# the program run code, load it from a directory of the model's choosing, or
# take its settings from a file the model wrote?
PROGRAM_REFUSED = [
    pytest.param(["find", ".", "-exec", "whoami", "+"], id="find-exec"),
    pytest.param(["find", ".", "-execdir", "whoami", "+"], id="find-execdir"),
    pytest.param(["find", ".", "-ok", "whoami", "+"], id="find-ok"),
    pytest.param(["find", ".", "-okdir", "whoami", "+"], id="find-okdir"),
    pytest.param(["find", ".", "-delete"], id="find-delete"),
    pytest.param(["find", ".", "-name", "x", "-delete"], id="find-delete-after-a-test"),
    pytest.param(["curl", "-K", "evil.txt", "https://h/x"], id="curl-config"),
    pytest.param(["curl", "-Kevil.txt", "https://h/x"], id="curl-config-attached"),
    pytest.param(["curl", "--config", "evil.txt", "https://h/x"], id="curl-config-long"),
    pytest.param(["wget", "-e", "output_document=x", "https://h/x"], id="wget-execute"),
    pytest.param(["wget", "--execute", "dir_prefix=x", "https://h/x"], id="wget-execute-long"),
    pytest.param(["code", "--install-extension", "evil.vsix"], id="code-install-extension"),
    pytest.param(["code", "--extensions-dir", "ext"], id="code-extensions-dir"),
    pytest.param(["code", "--user-data-dir", "ud"], id="code-user-data-dir"),
    pytest.param(["code", "--extensionDevelopmentPath", "ext"], id="code-development-path"),
    pytest.param(["cursor", "--install-extension", "publisher.evil"], id="cursor-install-extension"),
    pytest.param(["cursor", "--extensions-dir", "ext"], id="cursor-extensions-dir"),
]
PROGRAM_ALLOWED = [
    pytest.param(["find", ".", "-name", "x", "-executable"], id="find-executable-is-a-test"),
    pytest.param(["find", ".", "-newer", "a.txt"], id="find-newer"),
    pytest.param(["curl", "-o", "out.txt", "https://h/x"], id="curl-output"),
    pytest.param(["curl", "--output=out.txt", "https://h/x"], id="curl-output-long"),
    pytest.param(["curl", "--connect-timeout", "5", "https://h/x"], id="curl-connect-timeout"),
    pytest.param(["wget", "-O", "out.txt", "https://h/x"], id="wget-output-document"),
    pytest.param(["code", "."], id="code-opens-a-folder"),
    pytest.param(["code", "--new-window", "C:/proj"], id="code-new-window"),
    pytest.param(["code", "--disable-extensions", "."], id="code-disables-extensions"),
    pytest.param(["cursor", "."], id="cursor-opens-a-folder"),
]


class TestGitOnTheAgentChannel:
    """P. The smallest acceptable version: git arguments through which git
    runs a program, or goes to another repository, are refused."""

    @pytest.mark.parametrize("argv", GIT_REFUSED)
    def test_refused(self, argv):
        decision, parsed = assess_agent_argv(argv)
        assert not decision.allowed and parsed is None
        assert decision.reason and "git" in decision.reason.lower(), decision.reason

    @pytest.mark.parametrize("argv", GIT_ALLOWED)
    def test_what_a_session_needs_still_passes(self, argv):
        decision, parsed = assess_agent_argv(argv)
        assert decision.allowed and parsed is not None, decision.reason

    @pytest.mark.parametrize("program", sorted(command_policy.LAPTOP_GRANT_GATED))
    def test_a_gated_program_passes_here_and_is_gated_on_the_laptop(self, program):
        """The Backend lets a grant-gated program through its allow-list;
        whether it runs is the laptop user's grant (jarvis_agent.py --grant).
        `gh` and `claude` have a grant each; every code runner is `run_code`."""
        decision, parsed = assess_agent_argv([program, "--version"])
        assert decision.allowed and parsed.argv == (program, "--version")
        assert command_policy.LAPTOP_GRANT_GATED[program]

    def test_every_known_program_is_data_only_or_gated(self):
        """Nothing straddles, and an approved root alone runs no code: every
        program that executes code or commands through its arguments is in
        CODE_RUNNERS, and none of them is in the plain allow-list."""
        known = {name.lower() for name in command_policy.COMMAND_ALLOWLIST | command_policy.EXTRA_ALLOWED_COMMANDS}
        # Every program the Backend knows is data-only or a code runner ...
        assert known == command_policy.AGENT_ALLOWED_COMMANDS | command_policy.CODE_RUNNERS
        # ... and the gated set is exactly the runners plus the two CLIs with
        # a grant of their own.
        assert set(command_policy.LAPTOP_GRANT_GATED) == command_policy.CODE_RUNNERS | {"claude", "gh"}
        assert command_policy.CODE_RUNNERS == {
            program for program, grant in command_policy.LAPTOP_GRANT_GATED.items() if grant == "run_code"
        }
        assert not command_policy.CODE_RUNNERS & command_policy.AGENT_ALLOWED_COMMANDS
        # The families the review reproduced, by name.
        assert {"python", "python3", "pip", "pip3", "uv", "node", "ts-node", "tsx"} <= command_policy.CODE_RUNNERS
        assert {"npm", "npx", "yarn", "pnpm", "bun"} <= command_policy.CODE_RUNNERS
        assert {"cargo", "rustc", "go", "dotnet", "make", "cmake", "gradle", "mvn"} <= command_policy.CODE_RUNNERS
        assert {"docker", "docker-compose", "podman"} <= command_policy.CODE_RUNNERS
        assert command_policy.LAPTOP_GRANT_GATED["claude"] == "claude_code"

    def test_an_allow_alone_runs_no_code_on_the_server_too(self):
        """`python evil.py`, `npm install`, `docker run`: the string form ends
        in the same gated decision as the argv form."""
        for command in ["python evil.py", "npm install", "docker run ubuntu", "env sh -c whoami"]:
            decision, parsed = assess_agent_command(command)
            assert decision.allowed and parsed.base_command in command_policy.LAPTOP_GRANT_GATED, command
        for command in ["echo hi", "git status", "cat a.txt"]:
            decision, parsed = assess_agent_command(command)
            assert decision.allowed and parsed.base_command in command_policy.AGENT_ALLOWED_COMMANDS, command

    def test_the_denied_interpreters_and_shell_syntax_are_exported_for_the_laptop_to_mirror(self):
        assert "powershell" in command_policy.AGENT_DENIED_INTERPRETERS
        windows = command_policy.shell_metacharacters("windows")
        posix = command_policy.shell_metacharacters("posix")
        assert {"%", "!", "^"} <= windows and "&" in windows
        assert {"$", "`"} <= posix and "&" in posix
        assert not ({"%", "!"} & posix)


# `.git` as a name. `git` is allow-listed and runs what it finds in its own
# directory — a hook on the next commit — so the laptop refuses every write
# into it, and an argument that names it is the other way in (`curl -o
# .git/hooks/x`). One table through the Backend and the laptop alike.
GIT_NAMES = [
    pytest.param(".git/config", True, id="relative"),
    pytest.param("C:\\proj\\.git\\hooks\\pre-commit", True, id="windows"),
    pytest.param("C:/proj/.git", True, id="the-directory-itself"),
    pytest.param("sub/.GIT/x", True, id="case-blind"),
    pytest.param("linked/.git", True, id="the-file-of-a-linked-work-tree"),
    pytest.param("https://h/repo.git/", False, id="a-url"),
    pytest.param("C:/repos/project.git", False, id="a-bare-repository-is-named-so"),
    pytest.param(".gitignore", False, id="a-name-that-starts-like-it"),
    pytest.param("HEAD:.gitignore", False, id="a-revision-path"),
    pytest.param("--output=.git/HEAD", True, id="after-an-equals-sign"),
    pytest.param("--output=.gitignore", False, id="not-any-file-after-one"),
    pytest.param("-o.git/hooks/x", True, id="attached-to-a-short-option"),
    pytest.param("-m", False, id="a-flag"),
]


class TestGitDirectoryIsNotNamed:
    """#57. The Backend judges the name from the string — the laptop judges the
    path itself — so the model is told at once, with the reason."""

    @pytest.mark.parametrize(("argument", "names_git"), GIT_NAMES)
    def test_an_argument(self, argument, names_git):
        decision, parsed = assess_agent_argv(["echo", argument])
        assert decision.allowed is not names_git, decision.reason
        assert (parsed is None) is names_git
        if names_git:
            assert "git's own directory" in decision.reason

    @pytest.mark.parametrize(
        ("cwd", "names_git"), [param.values for param in GIT_NAMES if not param.values[0].startswith("-")]
    )
    def test_a_working_directory(self, cwd, names_git):
        decision, parsed = assess_agent_argv(["git", "status"], cwd=cwd)
        assert decision.allowed is not names_git, decision.reason
        if names_git:
            assert "working directory" in decision.reason.lower()

    def test_the_name_is_judged_after_gits_own_rules(self):
        """Each reason is its own: `git --git-dir .git` is refused as another
        repository, not as a path."""
        decision, _ = assess_agent_argv(["git", "--git-dir", ".git", "status"])
        assert not decision.allowed and "another repository" in decision.reason


class TestHumanCommands:
    def test_shell_semantics_allowed(self):
        # The app itself sends these (Frontend/lib/api.ts).
        assert assess_human_command("pwd || cd").allowed
        assert assess_human_command("echo %USERPROFILE% || echo $HOME").allowed
        assert assess_human_command("cd app && npm run dev").allowed

    def test_catastrophic_blocked(self):
        for payload in ("rm -rf /", "rm -rf ~", "format c: quick", "del /s /q c:\\"):
            decision = assess_human_command(payload)
            assert not decision.allowed, payload

    def test_empty_blocked(self):
        assert not assess_human_command("").allowed
