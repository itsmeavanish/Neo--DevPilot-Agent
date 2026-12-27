"""
Rule-based planning of "open" / "code" intents — the planner's fallback when
no LLM client is configured.

Regression tests for a bug where "Open Folder <path>" lost the path's case
and kept the word "folder" inside it, so the target never existed and VS Code
never launched.
"""

import pytest

from jarvis.agent.planner import Planner

USER_COMMAND = r"Open Folder C:\Users\7CIN\Desktop\LangChainAgent"
USER_PATH = r"C:\Users\7CIN\Desktop\LangChainAgent"


async def _plan(intent: str):
    return await Planner().create_plan(intent)


class TestOpenFolder:
    """Every "open <folder>" phrasing plans one `vscode` step for that folder."""

    async def test_exact_user_command_opens_the_folder_in_a_new_window(self):
        plan = await _plan(USER_COMMAND)

        assert [step.tool_name for step in plan.steps] == ["vscode"]
        assert plan.steps[0].params == {
            "action": "open_folder",
            "path": USER_PATH,
            "new_window": True,
        }

    @pytest.mark.parametrize(
        ("intent", "expected_path"),
        [
            (r"Open Folder C:\Users\7CIN\Desktop\LangChainAgent", USER_PATH),
            (r"open folder C:\Users\7CIN\Desktop\LangChainAgent", USER_PATH),
            (r"Open C:\Users\7CIN\Desktop\LangChainAgent", USER_PATH),
            (r"code C:\Users\7CIN\Desktop\My Project", r"C:\Users\7CIN\Desktop\My Project"),
            (r'Open Folder "C:\Users\7CIN\Desktop\LangChainAgent"', USER_PATH),
        ],
    )
    async def test_path_keeps_its_case_and_spaces_and_drops_the_keyword(
        self, intent, expected_path
    ):
        plan = await _plan(intent)

        assert len(plan.steps) == 1
        assert plan.steps[0].tool_name == "vscode"
        assert plan.steps[0].params["action"] == "open_folder"
        assert plan.steps[0].params["path"] == expected_path


class TestOpenFile:
    async def test_open_file_opens_a_file_without_forcing_a_new_window(self):
        plan = await _plan(r"open file C:\Users\7CIN\Desktop\foo.py")

        assert len(plan.steps) == 1
        assert plan.steps[0].tool_name == "vscode"
        assert plan.steps[0].params["action"] == "open_file"
        assert plan.steps[0].params["path"] == r"C:\Users\7CIN\Desktop\foo.py"
        assert "new_window" not in plan.steps[0].params
