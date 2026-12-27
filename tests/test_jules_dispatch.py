"""
Dispatching a task to Jules: `run_jules_agent` creates a GitHub issue on the
paired laptop with the `gh` CLI — on the agent channel, as argv.

GitHub only lets you assign collaborators, and `jules` usually is not one,
so a dispatch that fails on the assignee is retried as a plain issue instead
of failing outright.

The registry is real; only the laptop's end of the WebSocket is faked. The
fake records every frame it receives and answers each from a script. Every
test then asserts the complete sequence, because these commands run on the
user's laptop: a stray one has to fail the test even when the dispatch still
succeeds.
"""

import json

import pytest

from jarvis.api.v1.mobile.external_agents import JulesRequest, run_jules_agent
from jarvis.devices import agent_registry, protocol

DEVICE_ID = "JULES01"
WORKSPACE = "C:\\code\\acme"
REPO = "acme/repo"
INTENT = "add a health endpoint (and log it)"
ISSUE_URL = f"https://github.com/{REPO}/issues/7"

TASK_BODY = "## Task\n\nadd a health endpoint (and log it)\n\n---\n*Created from DevPilot mobile app*"

# The frames, as (argv, stdin). Everything is argv + origin "agent" + the
# workspace as cwd: no PowerShell, no base64, no shell anywhere.
GH_VERSION_CHECK = (["gh", "--version"], None)
REPO_VIEW = (["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], None)
ISSUE_API = ["gh", "api", f"repos/{REPO}/issues", "--method", "POST", "--input", "-"]


def _issue_frame(assignees) -> tuple:
    """The frame that creates the issue: title and body travel as JSON on the
    program's stdin, so free text never has to be shell-safe."""
    issue = {"title": INTENT, "body": TASK_BODY}
    if assignees is not None:
        issue["assignees"] = assignees
    return (ISSUE_API, json.dumps(issue))


ISSUE_ASSIGNED = _issue_frame(["jules"])
ISSUE_UNASSIGNED = _issue_frame(None)
ISSUE_FOR_ME = _issue_frame(["@me"])

GH_INSTALLED = {"exit_code": 0, "stdout": "gh version 2.50.0"}
REPO_NAME = {"exit_code": 0, "stdout": REPO + "\n"}
ISSUE_CREATED = {"exit_code": 0, "stdout": json.dumps({"html_url": ISSUE_URL}), "stderr": ""}
NOT_A_COLLABORATOR = {
    "exit_code": 1, "stdout": "", "stderr": "HTTP 422: Validation Failed: 'jules' is not a collaborator",
}
ASSIGNEE_NOT_FOUND = {"exit_code": 1, "stdout": "", "stderr": "HTTP 404: assignee not found"}
NETWORK_UNREACHABLE = {"exit_code": 1, "stdout": "", "stderr": "network unreachable"}


class FakeLaptop:
    """The paired laptop's end of the WebSocket: records frames, answers from a script."""

    def __init__(self, registry, issue_replies, probe_reply=None):
        self.registry = registry
        self.issue_replies = list(issue_replies)
        self.probe_reply = probe_reply
        self.frames: list[dict] = []

    async def send_text(self, data):
        frame = json.loads(data)
        self.frames.append(frame)
        self.registry.handle_agent_response(DEVICE_ID, {"type": "result", "request_id": frame["request_id"],
                                                        **self._reply(frame)})

    async def close(self):
        pass

    @property
    def commands(self) -> list:
        """What ran, as (argv, stdin) — the part of each frame that matters."""
        return [(frame["argv"], frame.get("stdin")) for frame in self.frames]

    def _reply(self, frame):
        key = (frame["argv"], frame.get("stdin"))
        if key == GH_VERSION_CHECK:
            return self.probe_reply or GH_INSTALLED
        if key == REPO_VIEW:
            return REPO_NAME
        if frame["argv"] == ISSUE_API:
            return self.issue_replies.pop(0)
        raise AssertionError(f"unexpected frame sent to the laptop: {frame!r}")


@pytest.fixture
def pair_laptop(monkeypatch):
    """Register a scripted fake laptop and make it the one the endpoint finds."""
    async def register(issue_replies=(ISSUE_CREATED,), probe_reply=None):
        registry = agent_registry.AgentRegistry()
        monkeypatch.setattr(agent_registry, "get_agent_registry", lambda: registry)
        laptop = FakeLaptop(registry, issue_replies, probe_reply)
        await registry.register_agent(
            device_id=DEVICE_ID, hostname="LAPTOP", platform="Windows", websocket=laptop,
            protocol_version=protocol.PROTOCOL_VERSION, agent_version="test",
            capabilities=protocol.REQUEST_TYPES,
        )
        return laptop

    return register


def _request(**overrides):
    return JulesRequest(**{
        "intent": INTENT, "repo": REPO, "pairing_code": DEVICE_ID, "workspace_root": WORKSPACE, **overrides,
    })


def _expected(*issue_frames) -> list:
    """The whole sequence the laptop must receive."""
    return [GH_VERSION_CHECK, *issue_frames]


def _ran(laptop) -> list:
    """The commands that reached the laptop — after checking every frame was
    a proper agent-channel frame."""
    assert laptop.frames, "nothing reached the laptop"
    for frame in laptop.frames:
        assert frame["origin"] == "agent", frame
        assert frame.get("cwd") == WORKSPACE, frame
        assert "command" not in frame, frame
    return laptop.commands


class TestIssueCreated:
    async def test_response_reports_the_created_issue(self, pair_laptop):
        laptop = await pair_laptop()

        response = await run_jules_agent(_request())

        assert response.success is True
        assert response.issue_url == ISSUE_URL
        assert _ran(laptop) == _expected(ISSUE_ASSIGNED)

    async def test_the_repo_comes_from_the_workspace_when_not_given(self, pair_laptop):
        laptop = await pair_laptop()

        response = await run_jules_agent(_request(repo=None))

        assert response.success is True
        assert _ran(laptop) == _expected(REPO_VIEW, ISSUE_ASSIGNED)

    async def test_a_title_with_shell_syntax_is_still_just_a_title(self, pair_laptop):
        """The old dispatch base64-wrapped the text into a PowerShell string;
        now it is data on the program's stdin and argv stays clean."""
        laptop = await pair_laptop()

        response = await run_jules_agent(_request(intent="fix a && b | (c) %PATH%"))

        assert response.success is True
        ((argv, stdin),) = [c for c in laptop.commands if c[0] == ISSUE_API]
        assert argv == ISSUE_API
        assert json.loads(stdin)["title"] == "fix a && b | (c) %PATH%"


class TestAssigneeFailure:
    @pytest.mark.parametrize(
        "assignee_error", [NOT_A_COLLABORATOR, ASSIGNEE_NOT_FOUND],
        ids=["not-a-collaborator", "assignee-not-found"],
    )
    async def test_issue_is_retried_without_an_assignee(self, pair_laptop, assignee_error):
        laptop = await pair_laptop(issue_replies=[assignee_error, ISSUE_CREATED])

        response = await run_jules_agent(_request())

        assert response.success is True
        assert response.issue_url == ISSUE_URL
        assert "created without assignee" in response.message
        assert _ran(laptop) == _expected(ISSUE_ASSIGNED, ISSUE_UNASSIGNED)

    async def test_any_other_failure_is_not_retried(self, pair_laptop):
        laptop = await pair_laptop(issue_replies=[NETWORK_UNREACHABLE])

        response = await run_jules_agent(_request())

        assert response.success is False
        assert response.message == "network unreachable"
        assert _ran(laptop) == _expected(ISSUE_ASSIGNED)


class TestAssigneeSetting:
    async def test_custom_assignee_reaches_the_laptop(self, pair_laptop):
        laptop = await pair_laptop()

        await run_jules_agent(_request(assignee="@me"))

        assert _ran(laptop) == _expected(ISSUE_FOR_ME)

    def test_request_defaults_to_jules(self):
        assert JulesRequest(intent="x").assignee == "jules"

    def test_request_keeps_an_explicit_empty_assignee(self):
        assert JulesRequest(intent="x", assignee="").assignee == ""


class TestTheLaptopDecides:
    async def test_an_ungranted_github_cli_is_reported_with_the_laptops_own_remediation(self, pair_laptop):
        """`gh` passes the Backend's allow-list but runs only with the laptop
        user's grant. The laptop's typed refusal is what the phone is told."""
        laptop = await pair_laptop(probe_reply={
            "success": False, "error_type": "grant_required", "exit_code": -1,
            "error": 'Not granted on this laptop: the GitHub CLI (gh). Run: python "x" --grant github_cli',
        })

        response = await run_jules_agent(_request())

        assert response.success is False
        assert "--grant github_cli" in response.message
        assert laptop.commands == [GH_VERSION_CHECK]

    async def test_a_workspace_outside_every_approved_root_is_not_run_in(self, pair_laptop):
        laptop = await pair_laptop(probe_reply={
            "success": False, "error_type": "workspace_not_approved", "exit_code": -1,
            "error": "Not an approved root: C:\\code\\acme",
        })

        response = await run_jules_agent(_request())

        assert response.success is False
        assert "Not an approved root" in response.message
        assert laptop.commands == [GH_VERSION_CHECK]

    async def test_a_repo_name_that_is_not_a_repo_name_is_refused_here(self, pair_laptop):
        laptop = await pair_laptop()

        response = await run_jules_agent(_request(repo="../../user"))

        assert response.success is False
        assert laptop.commands == [GH_VERSION_CHECK]

    async def test_a_dispatch_without_a_workspace_never_reaches_the_laptop(self, pair_laptop):
        laptop = await pair_laptop()

        response = await run_jules_agent(_request(workspace_root=None))

        assert response.success is False
        assert "folder" in response.message.lower()
        assert laptop.commands == []

    async def test_gh_missing_on_the_laptop_is_explained(self, pair_laptop):
        laptop = await pair_laptop(probe_reply={
            "success": False, "error_type": "spawn_failed", "exit_code": -1,
            "error": "Executable not found on PATH: gh",
        })

        response = await run_jules_agent(_request())

        assert response.success is False
        assert "not installed" in response.message.lower()
