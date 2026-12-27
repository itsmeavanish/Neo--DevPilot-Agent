"""
Every platform that ships a default Backend URL must ship the same one.

The Backend runs on Render; the Phone app and the Laptop Agent are deployed
separately from it, so each carries its own copy of the default. These tests
keep those copies from drifting apart again (issue #17).
"""

import ast
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Independent source of truth: the production Backend (issue #17).
CANONICAL_BACKEND_URL = "https://neo-api-oths.onrender.com"


def _source(*parts: str) -> str:
    """Read a tracked file from the repo, whatever directory pytest was started in."""
    return REPO_ROOT.joinpath(*parts).read_text(encoding="utf-8")


def _laptop_agent_default_server_url() -> str:
    """The fallback in `SERVER_URL = os.getenv("JARVIS_SERVER", <default>)`.

    Read from the source tree rather than by importing: importing the agent
    pip-installs its dependencies and writes a pairing code under ~/.jarvis.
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


class TestAppManifestDefault:
    """`Frontend/app.json` — `expo.extra.serverUrl`."""

    def test_extra_server_url_is_the_canonical_backend(self):
        manifest = json.loads(_source("Frontend", "app.json"))
        assert manifest["expo"]["extra"]["serverUrl"] == CANONICAL_BACKEND_URL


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
