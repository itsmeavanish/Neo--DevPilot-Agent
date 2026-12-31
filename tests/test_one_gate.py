"""
Each gate has one implementation, and this keeps it that way.

The review of PR #56 found two gates that had grown a second copy:
the manual terminal's typo-guard lived in `pairing.py` and again, inline, in
`agent_ws.py` — and the copies had drifted (one accepted a whitespace-only
line); the laptop's refusal was recognised by a helper in
`external_agents.py` and by an inline test in `git.py`.

The behaviour is pinned where the routes are tested. What is pinned here is
structure: a call to the guard, or a test of the refusal set, in any other
module of the Backend is a second copy again.
"""

import ast

from tests.repo_tree import REPO_ROOT, tracked_files

BACKEND = REPO_ROOT / "src" / "jarvis"


def _modules_that(predicate) -> list[str]:
    """Backend modules (tracked, under src/jarvis) with a node `predicate`
    accepts — as paths from src/jarvis."""
    found = []
    for path in tracked_files("src/jarvis", suffixes={".py"}):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(predicate(node) for node in ast.walk(tree)):
            found.append(path.relative_to(BACKEND).as_posix())
    return found


def _named(node: ast.AST, name: str) -> bool:
    """`name(...)` or `x.name(...)` — a call — or the bare name."""
    if isinstance(node, ast.Call):
        func = node.func
        return (isinstance(func, ast.Name) and func.id == name) or (
            isinstance(func, ast.Attribute) and func.attr == name
        )
    if isinstance(node, ast.Attribute):
        return node.attr == name
    return isinstance(node, ast.Name) and node.id == name


class TestOneGateEach:
    def test_the_typo_guard_is_called_from_one_module(self):
        callers = _modules_that(lambda node: isinstance(node, ast.Call) and _named(node, "assess_human_command"))

        assert callers == ["api/manual_terminal.py"]

    def test_the_laptop_refusals_are_recognised_in_one_module(self):
        users = _modules_that(lambda node: _named(node, "LAPTOP_REFUSALS"))

        assert users == ["devices/protocol.py"]

    def test_whoever_sends_on_the_manual_terminal_calls_the_gate(self):
        def calls(name: str):
            return set(_modules_that(
                lambda node: isinstance(node, ast.Call) and _named(node, name)
            ))

        senders = calls("send_command_to_agent")
        guarded = calls("manual_terminal_check")

        assert senders == {"api/v1/agent_ws.py", "api/v1/pairing.py"}
        assert senders == guarded
