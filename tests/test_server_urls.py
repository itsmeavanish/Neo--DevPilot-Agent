"""
Every platform that ships a default Backend URL must ship the same one.

The Backend runs on Render; the Phone app and the Laptop Agent are deployed
separately from it, so each carries its own copy of the default. These tests
keep those copies from drifting apart again (issue #17).
"""

import ast
import re

from tests.repo_tree import REPO_ROOT

# Independent source of truth: the production Backend (issue #17).
CANONICAL_BACKEND_URL = "https://neo-api-oths.onrender.com"


def _source(*parts: str) -> str:
    """Read a tracked file from the repo, whatever directory pytest was started
    in. Each default lives in one named file, so nothing here walks the tree:
    a nested worktree or a `node_modules` is never descended into."""
    return REPO_ROOT.joinpath(*parts).read_text(encoding="utf-8")


def _laptop_agent_default_server_url() -> str:
    """The fallback in `SERVER_URL = os.getenv("JARVIS_SERVER", <default>)`.

    Read from the source tree rather than by importing: importing the agent
    pip-installs its dependencies and writes its device id under ~/.jarvis.
    """
    expected_shape = "SERVER_URL must be os.getenv('JARVIS_SERVER', <default>)"
    for node in ast.parse(_source("agent-installer", "jarvis_agent.py")).body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "SERVER_URL" for t in node.targets):
            continue
        call = node.value
        assert isinstance(call, ast.Call) and len(call.args) == 2, expected_shape
        default = call.args[1]
        assert isinstance(default, ast.Constant) and isinstance(default.value, str), expected_shape
        return default.value
    raise AssertionError("SERVER_URL default not found in agent-installer/jarvis_agent.py")


def _installer_default_server_url() -> str:
    """The `set "SERVER_URL=https://…"` used when the installer gets no argument.

    Only a literal URL matches, so the `%~1` argument-override branch next to
    it can never be mistaken for the default.
    """
    match = re.search(r'set "SERVER_URL=(https://[^"]+)"', _source("agent-installer", "install.bat"))
    assert match, 'default `set "SERVER_URL=https://…"` not found in agent-installer/install.bat'
    return match.group(1)


def _phone_app_default_backend_url() -> str:
    """The `export const DEFAULT_BACKEND_URL = '…'` the app falls back to."""
    match = re.search(
        r"export const DEFAULT_BACKEND_URL = '([^']+)'", _source("Frontend", "lib", "config.ts")
    )
    assert match, "DEFAULT_BACKEND_URL not found in Frontend/lib/config.ts"
    return match.group(1)


class TestLaptopAgentDefault:
    """`agent-installer/jarvis_agent.py` — the `JARVIS_SERVER` fallback."""

    def test_default_server_url_is_the_canonical_backend(self):
        assert _laptop_agent_default_server_url() == CANONICAL_BACKEND_URL


class TestInstallerDefault:
    """`agent-installer/install.bat` — the URL written when no argument is given."""

    def test_default_server_url_is_the_canonical_backend(self):
        assert _installer_default_server_url() == CANONICAL_BACKEND_URL


class TestPhoneAppDefault:
    """`Frontend/lib/config.ts` — `DEFAULT_BACKEND_URL`."""

    def test_default_backend_url_is_the_canonical_backend(self):
        assert _phone_app_default_backend_url() == CANONICAL_BACKEND_URL


class TestShippedDefaultsAgree:
    def test_agent_installer_and_app_defaults_are_identical(self):
        assert (
            len(
                {
                    _laptop_agent_default_server_url(),
                    _installer_default_server_url(),
                    _phone_app_default_backend_url(),
                }
            )
            == 1
        )


def _installer_launch_line() -> str:
    """What `install.bat` writes into `run_agent.bat` to start the agent:
    the venv's Python and `jarvis_agent.py`, inside `%JARVIS_DIR%`."""
    installer = _source("agent-installer", "install.bat")
    jarvis_dir = re.search(r'set "JARVIS_DIR=([^"]+)"', installer)
    launch = re.search(r'echo (".*?python\.exe" jarvis_agent\.py)\r?\n', installer)
    assert jarvis_dir, 'default `set "JARVIS_DIR=…"` not found in install.bat'
    assert launch, "the agent's launch line (the venv python, then jarvis_agent.py) not found in install.bat"
    return jarvis_dir.group(1), launch.group(1)


def _agent_commands(readme: str) -> list[str]:
    """Every line of the README that runs `jarvis_agent.py` with a flag —
    whatever it starts with, so a drifted one is found, not skipped."""
    return [line.strip() for line in readme.splitlines() if re.search(r'jarvis_agent\.py"\s+--', line)]


class TestReadmeCommandsAreTheInstallers:
    """Every `jarvis_agent.py` command the README tells a laptop user to run
    (`--allow`, `--grant`, …) starts with the interpreter and the script the
    installer put there. A README that recommends another Python, or another
    copy of the agent, edits a policy file the running agent never reads."""

    def test_every_readme_command_starts_the_way_the_installer_does(self):
        jarvis_dir, launch = _installer_launch_line()
        # The interpreter exactly as the launch line writes it, quotes and all.
        python = launch.split(" ", 1)[0].replace("%JARVIS_DIR%", jarvis_dir)
        expected_start = f'{python} "{jarvis_dir}\\jarvis_agent.py"'

        commands = _agent_commands(_source("README.md"))
        assert len(commands) >= 3, commands  # --allow, --grant run_code, --grant manual_terminal

        for command in commands:
            assert command.startswith(expected_start), (command, expected_start)

    def test_the_readme_recommends_what_the_agent_offers(self):
        """`--grant run_code` is in the README for the coding use case, and
        the agent knows that grant."""
        readme = _source("README.md")
        assert "--grant run_code" in readme
        assert "`--allow <dir>` alone lets the model run" in readme
        agent = ast.parse(_source("agent-installer", "jarvis_agent.py"))
        # `GRANT_<NAME> = "<grant>"`, then the names OPTIONAL_GRANTS lists.
        strings = {
            target.id: node.value.value
            for node in agent.body if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Name)
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        }
        offered_on_request = next(
            node for node in agent.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "OPTIONAL_GRANTS" for t in node.targets)
        )
        names = {strings[item.id] for item in offered_on_request.value.elts}
        for flag in re.findall(r"--grant ([a-z_]+)", readme):
            assert flag in names, f"README recommends --grant {flag}, which the agent does not offer"
