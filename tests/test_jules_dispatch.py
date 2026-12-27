"""
Dispatching a task to Jules: `run_jules_agent` creates a GitHub issue on the
paired laptop with `gh issue create`.

GitHub only lets you assign collaborators, and `jules` usually is not one,
so a dispatch that fails on the assignee is retried as a plain issue instead
of failing outright.

The registry is real; only the laptop's end of the WebSocket is faked. The
fake records every command it receives and answers each from a script. Every
test then asserts the complete sequence, because these commands run on the
user's laptop: a stray one has to fail the test even when the dispatch still
succeeds. (The fake also raises on a command it cannot answer, but the
registry swallows that and turns it into an error reply, so the sequence
assertion is the real guard.)
"""

import base64
import json

import pytest

from jarvis.api.v1.mobile.external_agents import JulesRequest, run_jules_agent
from jarvis.devices import agent_registry, protocol

DEVICE_ID = "JULES01"
REPO = "acme/repo"
INTENT = "add a health endpoint"
ISSUE_URL = f"https://github.com/{REPO}/issues/7"

# Every dispatch opens with these two probes.
GH_VERSION_CHECK = "gh --version"
OS_PROBE = "uname 2>nul || echo Windows"

# What the issue must contain. The laptop receives both base64-encoded.
TASK_BODY = "## Task\n\nadd a health endpoint\n\n---\n*Created from DevPilot mobile app*"
TITLE_B64 = base64.b64encode(INTENT.encode("utf-8")).decode("ascii")
BODY_B64 = base64.b64encode(TASK_BODY.encode("utf-8")).decode("ascii")

WINDOWS_ISSUE_ASSIGNED = (
    "powershell -Command \""
    "$title = [System.Text.Encoding]::UTF8.GetString("
    f"[Convert]::FromBase64String('{TITLE_B64}')); "
    "$body = [System.Text.Encoding]::UTF8.GetString("
    f"[Convert]::FromBase64String('{BODY_B64}')); "
    "gh issue create --repo 'acme/repo' --title $title --body $body --assignee 'jules'\""
)
WINDOWS_ISSUE_UNASSIGNED = WINDOWS_ISSUE_ASSIGNED.replace(" --assignee 'jules'", "")
WINDOWS_ISSUE_FOR_ME = WINDOWS_ISSUE_ASSIGNED.replace("--assignee 'jules'", "--assignee '@me'")

LINUX_ISSUE_ASSIGNED = (
    'gh issue create --repo "acme/repo" '
    f'--title "$(echo {TITLE_B64} | base64 -d)" '
    f'--body "$(echo {BODY_B64} | base64 -d)" --assignee "jules"'
)
LINUX_ISSUE_UNASSIGNED = LINUX_ISSUE_ASSIGNED.replace(' --assignee "jules"', "")

GH_INSTALLED = {"exit_code": 0, "stdout": "gh version 2.50.0"}
ISSUE_CREATED = {"exit_code": 0, "stdout": ISSUE_URL, "stderr": ""}
NOT_A_COLLABORATOR = {
    "exit_code": 1,
    "stdout": "",
    "stderr": "HTTP 422: Validation Failed: 'jules' is not a collaborator",
}
ASSIGNEE_NOT_FOUND = {"exit_code": 1, "stdout": "", "stderr": "HTTP 404: assignee not found"}
NETWORK_UNREACHABLE = {"exit_code": 1, "stdout": "", "stderr": "network unreachable"}


class FakeLaptop:
    """The paired laptop's end of the WebSocket: records commands, answers from a script."""

    def __init__(self, registry, platform_name, issue_replies):
        self.registry = registry
        self.platform_name = platform_name
        self.issue_replies = list(issue_replies)
        self.commands = []

    async def send_text(self, data):
        message = json.loads(data)
        self.commands.append(message["command"])
        reply = self._reply(message["command"])
        self.registry.handle_agent_response(
            DEVICE_ID, {"request_id": message["request_id"], **reply}
        )

    async def close(self):
        pass

    def _reply(self, command):
        if command == GH_VERSION_CHECK:
            return GH_INSTALLED
        if command == OS_PROBE:
            return {"exit_code": 0, "stdout": self.platform_name}
        if command.startswith("gh issue create") or command.startswith("powershell -Command"):
            return self.issue_replies.pop(0)
        raise AssertionError(f"unexpected command sent to the laptop: {command!r}")


@pytest.fixture
def pair_laptop(monkeypatch):
    """Register a scripted fake laptop and make it the one the endpoint finds."""
    async def register(platform_name="Windows", issue_replies=(ISSUE_CREATED,)):
        registry = agent_registry.AgentRegistry()
        monkeypatch.setattr(agent_registry, "get_agent_registry", lambda: registry)
        laptop = FakeLaptop(registry, platform_name, issue_replies)
        await registry.register_agent(
            device_id=DEVICE_ID, hostname="LAPTOP", platform=platform_name, websocket=laptop,
            protocol_version=protocol.PROTOCOL_VERSION, agent_version="test",
            capabilities=protocol.REQUEST_TYPES,
        )
        return laptop

    return register


def _request(**overrides):
    return JulesRequest(intent=INTENT, repo=REPO, pairing_code=DEVICE_ID, **overrides)


def _expected(*issue_commands: str) -> list[str]:
    """The whole sequence the laptop must receive: the two probes, then the issue commands."""
    return [GH_VERSION_CHECK, OS_PROBE, *issue_commands]


class TestIssueCreated:
    async def test_response_reports_the_created_issue(self, pair_laptop):
        laptop = await pair_laptop("Windows")

        response = await run_jules_agent(_request())

        assert response.success is True
        assert response.issue_url == ISSUE_URL
        assert laptop.commands == _expected(WINDOWS_ISSUE_ASSIGNED)

    async def test_windows_laptop_receives_exactly_one_assigned_command(self, pair_laptop):
        laptop = await pair_laptop("Windows")

        await run_jules_agent(_request())

        assert laptop.commands == _expected(WINDOWS_ISSUE_ASSIGNED)

    async def test_linux_laptop_receives_exactly_the_posix_form(self, pair_laptop):
        laptop = await pair_laptop("Linux")

        await run_jules_agent(_request())

        assert laptop.commands == _expected(LINUX_ISSUE_ASSIGNED)


class TestAssigneeFailure:
    @pytest.mark.parametrize(
        ("platform_name", "assigned", "unassigned"),
        [
            ("Windows", WINDOWS_ISSUE_ASSIGNED, WINDOWS_ISSUE_UNASSIGNED),
            ("Linux", LINUX_ISSUE_ASSIGNED, LINUX_ISSUE_UNASSIGNED),
        ],
        ids=["windows", "linux"],
    )
    @pytest.mark.parametrize(
        "assignee_error",
        [NOT_A_COLLABORATOR, ASSIGNEE_NOT_FOUND],
        ids=["not-a-collaborator", "assignee-not-found"],
    )
    async def test_issue_is_retried_without_an_assignee(
        self, pair_laptop, platform_name, assigned, unassigned, assignee_error
    ):
        laptop = await pair_laptop(platform_name, issue_replies=[assignee_error, ISSUE_CREATED])

        response = await run_jules_agent(_request())

        assert response.success is True
        assert response.issue_url == ISSUE_URL
        assert "created without assignee" in response.message
        assert laptop.commands == _expected(assigned, unassigned)

    async def test_any_other_failure_is_not_retried(self, pair_laptop):
        laptop = await pair_laptop("Windows", issue_replies=[NETWORK_UNREACHABLE])

        response = await run_jules_agent(_request())

        assert response.success is False
        assert response.message == "network unreachable"
        assert laptop.commands == _expected(WINDOWS_ISSUE_ASSIGNED)


class TestAssigneeSetting:
    async def test_custom_assignee_reaches_the_laptop(self, pair_laptop):
        laptop = await pair_laptop("Windows")

        await run_jules_agent(_request(assignee="@me"))

        assert laptop.commands == _expected(WINDOWS_ISSUE_FOR_ME)

    def test_request_defaults_to_jules(self):
        assert JulesRequest(intent="x").assignee == "jules"

    def test_request_keeps_an_explicit_empty_assignee(self):
        assert JulesRequest(intent="x", assignee="").assignee == ""
