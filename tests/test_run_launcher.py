"""
The dev launcher (run.py) enforces the toolchain the lock files assume: the
Python 3.12 floor is a requirement, and a missing package points at the same
locked install CI uses.
"""

import builtins
import importlib.util
import sys
from pathlib import Path

import pytest

_LAUNCHER = Path(__file__).resolve().parents[1] / "run.py"


def _launcher():
    spec = importlib.util.spec_from_file_location("jarvis_dev_launcher", _LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "version, allowed",
    [
        ((3, 12, 0), True),
        ((3, 14, 2), True),
        ((3, 11, 15), False),
        ((3, 9, 1), False),
    ],
)
def test_python_floor(version, allowed, capsys):
    assert _launcher().check_python_version(version) is allowed
    out = capsys.readouterr().out
    if allowed:
        assert "required" not in out
    else:
        assert "3.12+ required" in out


def test_missing_packages_point_at_the_locked_install(monkeypatch, capsys):
    real_import = builtins.__import__

    def without_packages(name, *args, **kwargs):
        if name in {"fastapi", "uvicorn", "pydantic", "httpx"}:
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_packages)

    assert _launcher().check_requirements() is False
    out = capsys.readouterr().out
    assert "pip install --require-hashes -r requirements-dev.lock" in out
    assert "pip install --no-deps -e ." in out


@pytest.mark.parametrize("args", [[], ["--check"], ["--dev"]])
def test_launcher_refuses_to_run_below_the_floor(args, monkeypatch):
    launcher = _launcher()
    monkeypatch.setattr(sys, "argv", ["run.py", *args])
    monkeypatch.setattr(launcher, "check_python_version", lambda version_info=None: False)

    with pytest.raises(SystemExit) as exit_info:
        launcher.main()
    assert exit_info.value.code == 1


def test_check_exits_non_zero_when_a_check_fails(monkeypatch, capsys):
    launcher = _launcher()
    monkeypatch.setattr(sys, "argv", ["run.py", "--check"])
    monkeypatch.setattr(launcher, "check_python_version", lambda version_info=None: False)

    with pytest.raises(SystemExit) as exit_info:
        launcher.main()
    assert exit_info.value.code == 1
    assert "Ready to start" not in capsys.readouterr().out
