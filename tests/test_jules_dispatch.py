"""
Dispatching a task to Jules: `run_jules_agent` creates a GitHub issue on the
paired laptop with `gh issue create`.

GitHub only lets you assign collaborators, and `jules` usually is not one,
so a dispatch that fails on the assignee is retried as a plain issue instead
of failing outright. These tests drive the real agent registry; only the
laptop's side of the WebSocket is faked.
"""

import json

import pytest

from jarvis.api.v1.mobile.external_agents import JulesRequest, run_jules_agent
from jarvis.devices import agent_registry

DEVICE_ID = "JULES01"
REPO = "acme/repo"
ISSUE_URL = f"https://github.com/{REPO}/issues/7"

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
    """The paired laptop's side of the WebSocket: answers each command from a script."""

    def __init__(self, registry, platform_name, issue_replies):
        self.registry = registry
        self.platform_name = platform_name
        self.issue_replies = list(issue_replies)
        self.commands = []

    async def send_text(self, data):
        message = json.loads(data)
        self.commands.append(message["command"])
        self.registry.handle_agent_response(
            DEVICE_ID, {"request_id": message["request_id"], **self._reply(message["command"])}
        )

    async def close(self):
        pass

    def _reply(self, command):
        if command.startswith("gh --version"):
            return GH_INSTALLED
        if command.startswith("uname"):
            return {"exit_code": 0, "stdout": self.platform_name}
        if "gh issue create" in command:
            return self.issue_replies.pop(0)
        raise AssertionError(f"unexpected command sent to the laptop: {command!r}")

    @property
    def issue_commands(self):
        return [c for c in self.commands if "gh issue create" in c]


@pytest.fixture
def paired_laptop(monkeypatch):
    """Build a fake laptop; the test registers it through the returned function."""
    made = {}

    def register(platform_name="Windows", issue_replies=(ISSUE_CREATED,)):
        registry = agent_registry.AgentRegistry()
        monkeypatch.setattr(agent_registry, "_registry", registry)
        laptop = FakeLaptop(registry, platform_name, issue_replies)
        registry.register_agent(
            device_id=DEVICE_ID, hostname="LAPTOP", platform=platform_name, websocket=laptop
        )
        made["laptop"] = laptop
        return laptop

    return register


def _request(**overrides):
    return JulesRequest(intent="add a health endpoint", repo=REPO, pairing_code=DEVICE_ID, **overrides)


class TestIssueCreated:
    async def test_windows_laptop_gets_one_issue_command_assigned_to_jules(self, paired_laptop):
        laptop = paired_laptop("Windows")

        response = await run_jules_agent(_request())

        assert response.success is True
        assert response.issue_url == ISSUE_URL
        assert len(laptop.issue_commands) == 1
        assert "--repo 'acme/repo'" in laptop.issue_commands[0]
        assert "--assignee 'jules'" in laptop.issue_commands[0]

    async def test_linux_laptop_gets_the_posix_form_of_the_command(self, paired_laptop):
        laptop = paired_laptop("Linux")

        response = await run_jules_agent(_request())

        assert response.success is True
        assert len(laptop.issue_commands) == 1
        command = laptop.issue_commands[0]
        assert command.startswith('gh issue create --repo "acme/repo"')
        assert "base64 -d" in command
        assert '--assignee "jules"' in command


class TestAssigneeFailure:
    @pytest.mark.parametrize(
        "assignee_error",
        [NOT_A_COLLABORATOR, ASSIGNEE_NOT_FOUND],
        ids=["not-a-collaborator", "assignee-not-found"],
    )
    async def test_issue_is_retried_without_an_assignee(self, paired_laptop, assignee_error):
        laptop = paired_laptop("Windows", issue_replies=[assignee_error, ISSUE_CREATED])

        response = await run_jules_agent(_request())

        assert response.success is True
        assert response.issue_url == ISSUE_URL
        assert len(laptop.issue_commands) == 2
        assert "--assignee" in laptop.issue_commands[0]
        assert "--assignee" not in laptop.issue_commands[1]
        assert "created without assignee" in response.message

    async def test_any_other_failure_is_not_retried(self, paired_laptop):
        laptop = paired_laptop("Windows", issue_replies=[NETWORK_UNREACHABLE])

        response = await run_jules_agent(_request())

        assert response.success is False
        assert response.message == "network unreachable"
        assert len(laptop.issue_commands) == 1


class TestAssigneeSetting:
    async def test_custom_assignee_reaches_the_laptop(self, paired_laptop):
        laptop = paired_laptop("Windows")

        response = await run_jules_agent(_request(assignee="@me"))

        assert response.success is True
        assert "--assignee '@me'" in laptop.issue_commands[0]

    def test_request_defaults_to_jules(self):
        assert JulesRequest(intent="x").assignee == "jules"

    def test_request_keeps_an_explicit_empty_assignee(self):
        assert JulesRequest(intent="x", assignee="").assignee == ""
