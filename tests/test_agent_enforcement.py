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
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.test_phase1_reliability import load_agent_module

AGENT_FILE = Path(__file__).resolve().parents[1] / "agent-installer" / "jarvis_agent.py"

# A Windows laptop's directories, as pure strings. Every test that uses them
# judges the path lexically and so passes on any host.
WIN_ROOT = r"C:\Users\me\proj"
WIN_UNC_ROOT = r"\\fileserver\dev\proj"


# ─────────────────────────────────────────────────────────────────────────────
# A laptop: the real agent module with its HOME at tmp_path, no socket
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Laptop:
    mod: object
    agent: object
    tmp_path: Path
    sent: list = field(default_factory=list)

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
        await self.agent.handle_message(json.dumps({
            "type": msg_type, "request_id": "r1", "session_token": self.agent.session_token,
            **fields,
        }))
        return list(self.sent)

    def audit(self) -> list:
        return [json.loads(line) for line in self.mod.AUDIT_FILE.read_text(encoding="utf-8").splitlines()]


@pytest.fixture()
def laptop(tmp_path, monkeypatch) -> Laptop:
    mod = load_agent_module(tmp_path, monkeypatch)
    agent = mod.JarvisAgent.__new__(mod.JarvisAgent)
    agent.hmac_secret = None
    agent.ws = None
    agent.session_token = "test-session"
    agent._send_lock = asyncio.Lock()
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
        assert f'python "{AGENT_FILE}" --allow "{work}"' in reply["error"]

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


class TestPathEscapes:
    @pytest.mark.parametrize(("path", "inside"), WIN_ESCAPE_OR_INSIDE)
    def test_windows_paths(self, laptop, path, inside):
        _write_policy(laptop.mod, [WIN_ROOT])
        resolved, failure = laptop.mod.resolve_in_approved_root(path)
        if inside:
            assert failure is None, (path, failure)
            assert resolved
        else:
            assert resolved is None, path
            assert failure[0] == "workspace_not_approved", (path, failure)

    @pytest.mark.parametrize(("path", "inside"), WIN_ESCAPE_OR_INSIDE)
    async def test_the_file_handlers_refuse_them_on_any_host(self, laptop, path, inside):
        """Each handler judges the path before touching the filesystem, so
        the refusal is the same on a Linux test host as on the Windows
        laptop the path belongs to."""
        _write_policy(laptop.mod, [WIN_ROOT])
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

    def test_a_unc_root_contains_its_own_share_only(self, laptop):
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
    def test_a_path_windows_would_rewrite_is_refused_before_any_root_is_consulted(self, laptop, path):
        """Relative paths resolve against wherever the agent was started;
        a component Windows silently rewrites (`.. `, `...`, `file.`) is a
        `..` escape wearing a disguise. Both are refused by name."""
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
            (r"C:\home\me\proj\a.txt", False),
        ],
    )
    def test_posix_paths(self, laptop, path, inside):
        _write_policy(laptop.mod, ["/home/me/proj"])
        resolved, failure = laptop.mod.resolve_in_approved_root(path)
        if inside:
            assert failure is None, (path, failure)
        else:
            assert resolved is None, path
            assert failure[0] == "workspace_not_approved", (path, failure)

    def test_case_matters_on_a_posix_laptop(self, laptop):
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
