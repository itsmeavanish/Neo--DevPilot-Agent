"""
The server-authored senders on the agent channel (#25): the Claude Code
relay, the GitHub routes, the IDE quick actions.

The relay used to write a .ps1 onto the laptop and run it through
`powershell -ExecutionPolicy Bypass -File`; the GitHub status route sent
raw shell strings; the IDE quick actions sent `cd /d "..." && git ...`.
None of that goes over the wire any more. The registry is real, only the
laptop's end of the WebSocket is faked, and every test asserts the complete
frames the laptop receives — argv + origin "agent" + the workspace as cwd,
free text on stdin.
"""

import json

import pytest

from jarvis.devices import agent_registry, protocol
from jarvis.devices.agent_registry import AgentRegistry

DEVICE_ID = "RELY0001"
WORKSPACE = "C:\\code\\acme"
PROMPT = 'fix foo() && bar() | (baz) — "quoted", %PATH%, `backtick`'

OK = {"success": True, "exit_code": 0, "stdout": "", "stderr": ""}


def _refusal(error_type: str, error: str) -> dict:
    return {"success": False, "error_type": error_type, "error": error, "exit_code": -1, "stdout": "", "stderr": ""}


class FakeLaptop:
    """The laptop's end of the socket: records frames and answers each from
    `reply_for` (a function of the frame → result fields)."""

    def __init__(self, registry, reply_for, stream_lines=()):
        self.registry = registry
        self.reply_for = reply_for
        self.stream_lines = list(stream_lines)
        self.frames: list[dict] = []

    async def send_text(self, data):
        frame = json.loads(data)
        self.frames.append(frame)
        rid = frame["request_id"]
        reply = self.reply_for(frame)
        if frame["type"] == "execute_stream":
            for line in self.stream_lines:
                self.registry.handle_stream_message(DEVICE_ID, {"type": "stream_chunk", "request_id": rid, "data": line})
            self.registry.handle_stream_message(DEVICE_ID, {"type": "stream_end", "request_id": rid, **reply})
        else:
            self.registry.handle_agent_response(DEVICE_ID, {"type": "result", "request_id": rid, **reply})


    async def close(self):
        pass


def _by_argv(replies: dict, default=OK):
    """Answer each frame from a table keyed by its argv."""
    def reply_for(frame):
        return replies.get(tuple(frame["argv"]), default)
    return reply_for


async def _pair_laptop(monkeypatch, reply_for=None, stream_lines=()) -> FakeLaptop:
    registry = AgentRegistry()
    monkeypatch.setattr(agent_registry, "get_agent_registry", lambda: registry)
    laptop = FakeLaptop(registry, reply_for or _by_argv({}), stream_lines)
    await registry.register_agent(
        device_id=DEVICE_ID, hostname="LAPTOP", platform="Windows", websocket=laptop,
        protocol_version=protocol.PROTOCOL_VERSION, agent_version="test", capabilities=protocol.REQUEST_TYPES,
    )
    return laptop


def _ran(laptop, in_workspace=True) -> list:
    """What reached the laptop, as (type, argv, stdin) — after checking every
    frame was a proper agent-channel frame (in the workspace, unless told
    the sender has none)."""
    for frame in laptop.frames:
        assert frame["origin"] == "agent", frame
        if in_workspace:
            assert frame.get("cwd") == WORKSPACE, frame
        assert "command" not in frame, frame
    return [(f["type"], f["argv"], f.get("stdin")) for f in laptop.frames]


async def _events(response) -> list[dict]:
    """Every SSE event of the stream, in order."""
    out = []
    async for chunk in response.body_iterator:
        for line in chunk.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                out.append(json.loads(line[6:]))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Claude Code relay
# ─────────────────────────────────────────────────────────────────────────────

CLAUDE_VERSION = ["claude", "--version"]
CLAUDE_RUN = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
ASSISTANT_LINE = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed foo."}]}})
INIT_LINE = json.dumps({"type": "system", "subtype": "init", "model": "opus", "cwd": WORKSPACE})


def _errors(events: list) -> list:
    return [e["content"] for e in events if e["type"] == "error"]


def _request(**overrides):
    from jarvis.api.v1.mobile.external_agents import ClaudeCodeRequest
    return ClaudeCodeRequest(**{
        "message": PROMPT, "workspace_root": WORKSPACE, "pairing_code": DEVICE_ID, **overrides,
    })


class TestClaudeCodeRelay:
    async def test_the_run_is_argv_in_the_workspace_with_the_prompt_on_stdin(self, monkeypatch):
        from jarvis.api.v1.mobile.external_agents import claude_code_stream
        laptop = await _pair_laptop(
            monkeypatch, _by_argv({tuple(CLAUDE_VERSION): {**OK, "stdout": "2.1.0"}}), [INIT_LINE, ASSISTANT_LINE],
        )

        events = await _events(await claude_code_stream(_request()))

        assert _ran(laptop) == [
            ("execute", CLAUDE_VERSION, None),
            ("execute_stream", CLAUDE_RUN, PROMPT),
        ]
        assert "powershell" not in json.dumps(laptop.frames).lower()
        assert any(e["type"] == "token" and e["content"] == "Fixed foo." for e in events), events
        assert events[-1]["type"] == "done"

    async def test_continue_session_adds_the_flag(self, monkeypatch):
        from jarvis.api.v1.mobile.external_agents import claude_code_stream
        laptop = await _pair_laptop(monkeypatch, stream_lines=[ASSISTANT_LINE])
        await _events(await claude_code_stream(_request(continue_session=True)))
        assert laptop.frames[-1]["argv"] == CLAUDE_RUN + ["--continue"]

    async def test_without_a_workspace_nothing_reaches_the_laptop(self, monkeypatch):
        from jarvis.api.v1.mobile.external_agents import claude_code_stream
        laptop = await _pair_laptop(monkeypatch)
        events = await _events(await claude_code_stream(_request(workspace_root=None)))
        assert [e["type"] for e in events] == ["error"]
        assert "folder" in events[0]["content"].lower()
        assert laptop.frames == []

    @pytest.mark.parametrize(
        "error_type", ["grant_required", "workspace_not_approved", "rejected_command", "protected_path"],
    )
    async def test_the_laptops_refusal_is_relayed_as_it_came(self, monkeypatch, error_type):
        from jarvis.api.v1.mobile.external_agents import claude_code_stream
        laptop = await _pair_laptop(
            monkeypatch, _by_argv({tuple(CLAUDE_VERSION): _refusal(error_type, f"laptop says no ({error_type})")}),
        )
        events = await _events(await claude_code_stream(_request()))
        assert _errors(events) == [f"laptop says no ({error_type})"]
        assert len(laptop.frames) == 1

    async def test_a_missing_cli_is_explained(self, monkeypatch):
        from jarvis.api.v1.mobile.external_agents import claude_code_stream
        await _pair_laptop(
            monkeypatch, _by_argv({tuple(CLAUDE_VERSION): _refusal("spawn_failed", "Executable not found on PATH: claude")}),
        )
        events = await _events(await claude_code_stream(_request()))
        assert "not installed" in _errors(events)[0].lower()

    async def test_the_untrusted_workspace_warning_is_still_surfaced(self, monkeypatch):
        from jarvis.api.v1.mobile.external_agents import claude_code_stream
        laptop = await _pair_laptop(
            monkeypatch, _by_argv({tuple(CLAUDE_VERSION): {**OK, "stdout": "2.1.0"}}),
            stream_lines=["⚠ This workspace has not been trusted."],
        )
        laptop.reply_for = lambda frame: (
            {**OK, "stdout": "2.1.0"} if frame["type"] == "execute" else {"success": False, "exit_code": 1, "stderr": ""}
        )
        events = await _events(await claude_code_stream(_request()))
        assert any("hasn't been trusted" in text for text in _errors(events)), events


# ─────────────────────────────────────────────────────────────────────────────
# GitHub auth status: the laptop's gh is the login
# ─────────────────────────────────────────────────────────────────────────────

GH_TOKEN = ["gh", "auth", "token"]
GH_USER = ["gh", "api", "user", "--jq", ".login"]


class TestGitHubAuthStatus:
    async def test_the_token_sync_is_argv(self, monkeypatch, no_admin_key):
        from jarvis.api.v1.mobile import git
        saved = []
        laptop = await _pair_laptop(monkeypatch, _by_argv({
            tuple(GH_TOKEN): {**OK, "stdout": "ghp_example\n"},
            tuple(GH_USER): {**OK, "stdout": "octocat\n"},
        }))
        monkeypatch.setattr(git, "get_agent_registry", lambda: laptop.registry)
        monkeypatch.setattr(git, "get_stored_github_token", lambda: None)
        monkeypatch.setattr(git, "save_github_token", lambda tok, user: saved.append((tok, user)))

        status = await git.get_github_auth_status()

        assert [argv for _, argv, _ in _ran(laptop, in_workspace=False)] == [GH_TOKEN, GH_USER]
        assert saved == [("ghp_example", "octocat")]
        assert status.authenticated is True and status.username == "octocat"

    async def test_a_refusal_from_the_laptop_leaves_the_status_unauthenticated(self, monkeypatch, no_admin_key):
        from jarvis.api.v1.mobile import git
        laptop = await _pair_laptop(
            monkeypatch, _by_argv({tuple(GH_TOKEN): _refusal("grant_required", "Not granted on this laptop: the GitHub CLI (gh).")}),
        )
        monkeypatch.setattr(git, "get_agent_registry", lambda: laptop.registry)
        monkeypatch.setattr(git, "get_stored_github_token", lambda: None)

        status = await git.get_github_auth_status()

        assert [argv for _, argv, _ in _ran(laptop, in_workspace=False)] == [GH_TOKEN]
        assert status.authenticated is False
        assert "grant" in status.message.lower()

    @pytest.mark.parametrize(
        ("error_type", "workspace", "what_the_laptop_said"),
        [
            (
                "grant_required",
                "C:\\code\\acme",
                "Not granted on this laptop: the GitHub CLI (gh). The laptop user has to "
                "allow it once, on this laptop:\n\n    python \"C:\\Users\\me\\.jarvis\\jarvis_agent.py\" "
                "--grant github_cli",
            ),
            (
                "workspace_not_approved",
                None,
                "An agent-channel command runs inside an approved root, and this request named "
                "no working directory (cwd). Send an absolute cwd inside one.\n"
                "Approved roots on this laptop:\n  (none)\n"
                "Add one with: python \"C:\\Users\\me\\.jarvis\\jarvis_agent.py\" --allow \"C:\\path\\to\\project\"",
            ),
        ],
        ids=["not-granted", "no-workspace"],
    )
    async def test_the_laptops_own_remediation_is_relayed_as_it_came(
        self, monkeypatch, no_admin_key, error_type, workspace, what_the_laptop_said
    ):
        """Only the laptop knows its own paths and grants, so its refusal — the
        exact command, for that laptop — is the message. Not a reworded one
        with a relative path that would not run from everywhere."""
        from jarvis.api.v1.mobile import git
        saved = []
        laptop = await _pair_laptop(
            monkeypatch, _by_argv({tuple(GH_TOKEN): _refusal(error_type, what_the_laptop_said)}),
        )
        monkeypatch.setattr(git, "get_agent_registry", lambda: laptop.registry)
        monkeypatch.setattr(git, "get_stored_github_token", lambda: None)
        monkeypatch.setattr(git, "save_github_token", lambda tok, user: saved.append((tok, user)))

        status = await git.get_github_auth_status(workspace)

        assert status.authenticated is False and status.has_token is False
        assert status.message == what_the_laptop_said
        assert saved == []
        # One request only: a refused `gh auth token` is not followed by `gh api user`.
        assert [argv for _, argv, _ in _ran(laptop, in_workspace=False)] == [GH_TOKEN]


# ─────────────────────────────────────────────────────────────────────────────
# IDE quick actions: deterministic git, as argv
# ─────────────────────────────────────────────────────────────────────────────


class TestIdeQuickActions:
    @pytest.mark.parametrize(
        ("intent", "argv"),
        [
            ("git status", [["git", "status", "-sb"]]),
            ("pull the latest git changes", [["git", "pull"]]),
            ("stage everything and commit", [["git", "add", "-A"], ["git", "commit", "-F", "-"]]),
            ("run git log --oneline -5", [["git", "log", "--oneline", "-5"]]),
        ],
    )
    def test_intents_become_argv(self, intent, argv):
        from jarvis.api.ide_agent_actions import parse_agent_intent
        assert parse_agent_intent(intent)["argv"] == argv

    def test_a_commit_message_is_data_on_stdin_not_a_quoted_shell_argument(self):
        from jarvis.api.ide_agent_actions import parse_agent_intent
        spec = parse_agent_intent('commit with message "fix the login (OAuth) & redirect" and push')
        assert spec["argv"][0] == ["git", "add", "-A"]
        assert spec["argv"][1] == ["git", "commit", "-F", "-"]
        assert spec["stdin"][1] == "fix the login (OAuth) & redirect"
        assert spec["argv"][2] == ["git", "push", "-u", "origin", "main"]

    def test_a_generic_git_command_the_policy_refuses_is_refused_in_the_spec(self):
        from jarvis.api.ide_agent_actions import parse_agent_intent
        spec = parse_agent_intent("run git log --oneline & whoami")
        assert spec["argv"] == [] and spec["refused"]
        assert "shell syntax" in spec["refused"]
        # The summary still names what was refused, so the phone can say so.
        assert spec["summary"] == "git log --oneline & whoami"

    async def test_every_action_runs_as_argv_in_the_workspace(self, monkeypatch):
        from jarvis.api.ide_agent_actions import run_agent_action
        laptop = await _pair_laptop(monkeypatch, _by_argv({("git", "status", "-sb"): {**OK, "stdout": "## main"}}))

        result = await run_agent_action("git status", pairing_code=DEVICE_ID, workspace_root=WORKSPACE)

        assert _ran(laptop) == [("execute", ["git", "status", "-sb"], None)]
        assert result["handled"] is True and result["success"] is True
        assert result["steps"][0]["command"] == "git status -sb"

    async def test_without_a_workspace_nothing_reaches_the_laptop(self, monkeypatch):
        from jarvis.api.ide_agent_actions import run_agent_action
        laptop = await _pair_laptop(monkeypatch)

        result = await run_agent_action("git status", pairing_code=DEVICE_ID, workspace_root=None)

        assert result["success"] is False and "folder" in result["message"].lower()
        assert laptop.frames == []

    async def test_without_a_pairing_code_it_says_so_instead_of_failing_strangely(self):
        """The old fallback imported a module that no longer exists."""
        from jarvis.api.ide_agent_actions import run_agent_action
        result = await run_agent_action("git status")
        assert result["success"] is False
        assert "pair" in result["message"].lower()

    async def test_a_refused_action_is_a_failed_step_with_the_laptops_reason(self, monkeypatch):
        from jarvis.api.ide_agent_actions import run_agent_action
        laptop = await _pair_laptop(monkeypatch, _by_argv({
            ("git", "commit", "-F", "-"): _refusal("workspace_not_approved", "Not an approved root: C:\\code\\acme"),
        }))
        monkeypatch.setattr("jarvis.api.ide_agent_actions.get_agent_registry", lambda: laptop.registry, raising=False)

        result = await run_agent_action('commit with message "fix (x) & y"', pairing_code=DEVICE_ID, workspace_root=WORKSPACE)

        assert result["success"] is False
        assert "Not an approved root" in result["message"]
