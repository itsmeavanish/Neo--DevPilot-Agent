"""
Deterministic IDE agent actions (git) for reliable demos.

Parses natural-language intents into git argv and runs them on the paired
laptop — on the agent channel: argv with origin "agent", no shell, inside
the workspace. A commit message is the program's stdin, not a quoted shell
argument. Anything the command policy would refuse is refused in the spec,
before anything reaches the laptop.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from jarvis.core.logging import get_logger
from jarvis.security.command_policy import assess_agent_argv, assess_agent_command

logger = get_logger("jarvis.api.ide_agent")


def _extract_commit_message(intent: str) -> str:
    quoted = re.search(r'["\']([^"\']{3,120})["\']', intent)
    if quoted:
        return quoted.group(1)
    m = re.search(
        r"(?:commit|with message|message)\s+(?:as\s+)?(.{3,120}?)(?:\s+and\s+push|\s+to\s+|\s*$)",
        intent,
        re.I,
    )
    if m:
        return m.group(1).strip().strip('"').strip("'")[:120]
    return "Update from JARVIS"


def _extract_branch(intent: str) -> str:
    m = re.search(r"\b(?:to|on|branch)\s+(main|master|develop|dev|\S+)\b", intent, re.I)
    if m:
        b = m.group(1).lower()
        if b in ("main", "master", "develop", "dev"):
            return b
    if "main" in intent.lower():
        return "main"
    if "master" in intent.lower():
        return "master"
    return "main"


def _display(argv: list) -> str:
    """An argv as a person reads it (for the UI and the summary only — it
    is never executed)."""
    return " ".join(f'"{part}"' if " " in part else part for part in argv)


def _spec(steps: list, refused: str | None = None) -> dict[str, Any]:
    """`steps` is a list of (argv, stdin); `argv` is what runs, `stdin` what
    the program reads. A refused spec carries nothing that could run."""
    argv = [list(one) for one, _ in steps]
    stdin = [text for _, text in steps]
    summary = " -> ".join(_display(one) for one, _ in steps)
    if refused:
        return {"argv": [], "stdin": [], "summary": summary, "refused": refused}
    return {"argv": argv, "stdin": stdin, "summary": summary, "refused": None}


def parse_agent_intent(intent: str) -> Optional[dict[str, Any]]:
    """
    Return the action for an intent if it is a known workflow, else None.
    """
    t = (intent or "").lower().strip()
    if not t:
        return None

    steps: list[tuple[list, str | None]] = []

    # git status
    if re.search(r"\bgit\s+status\b", t) or t == "status":
        steps.append((["git", "status", "-sb"], None))
    # pull
    elif "pull" in t and ("git" in t or "sync" in t or "update" in t):
        steps.append((["git", "pull"], None))
    else:
        # add + commit + push patterns
        wants_add = any(x in t for x in ("add", "stage", "git add"))
        wants_commit = "commit" in t
        wants_push = "push" in t

        if wants_commit or (wants_add and wants_push) or (wants_add and wants_commit):
            if wants_add or wants_commit:
                steps.append((["git", "add", "-A"], None))
            if wants_commit:
                # The message is read from stdin: it is the user's own text.
                steps.append((["git", "commit", "-F", "-"], _extract_commit_message(intent)))
            if wants_push:
                steps.append((["git", "push", "-u", "origin", _extract_branch(intent)], None))
        else:
            # generic git command passthrough: "run git log"
            m = re.search(r"(?:run\s+)?git\s+(.+)", intent, re.I)
            if not m or len(m.group(1)) >= 200:
                return None
            sub = m.group(1).strip()
            if not sub or sub.lower() == "add":
                return None
            decision, parsed = assess_agent_command(f"git {sub}", "windows")
            if not decision.allowed or parsed is None:
                # Nothing here can run (a refused spec drops its argv); the step
                # is only what the summary names as refused.
                return _spec(
                    [(["git", *sub.split()], None)], refused=decision.reason or "Command not allowed",
                )
            steps.append((list(parsed.argv), None))

    # The command policy has the last word over every step.
    for argv, _ in steps:
        decision, _ = assess_agent_argv(argv, "windows")
        if not decision.allowed:
            return _spec(steps, refused=decision.reason or "Command not allowed")
    return _spec(steps)


async def run_agent_action(
    intent: str,
    *,
    pairing_code: Optional[str] = None,
    workspace_root: Optional[str] = None,
) -> dict[str, Any]:
    """
    Execute a parsed agent action. Returns structured result for the IDE UI.
    """
    spec = parse_agent_intent(intent)
    if not spec:
        return {
            "handled": False,
            "success": False,
            "message": "No built-in action matched. Try Agent mode with a clearer git request, or use chat.",
            "steps": [],
        }
    if spec["refused"]:
        return {
            "handled": True,
            "success": False,
            "message": f"**{spec['summary']}**\n[refused] {spec['refused']}",
            "steps": [],
            "summary": spec["summary"],
        }
    if not pairing_code:
        return {
            "handled": True,
            "success": False,
            "message": "Pair with a laptop first — git actions run on the paired laptop.",
            "steps": [],
            "summary": spec["summary"],
        }
    workspace = (workspace_root or "").strip()
    if not workspace:
        return {
            "handled": True,
            "success": False,
            "message": "Open a folder on the laptop first — git actions run inside a workspace.",
            "steps": [],
            "summary": spec["summary"],
        }

    from jarvis.devices.agent_registry import get_agent_registry

    reg = get_agent_registry()
    steps: list[dict[str, Any]] = []
    all_ok = True

    for argv, stdin in zip(spec["argv"], spec["stdin"]):
        step_out: dict[str, Any] = {
            "command": _display(argv) + (' <<"message"' if stdin else ""),
            "success": False,
        }

        try:
            raw = await reg.send_argv_to_agent(
                pairing_code.strip().upper(), argv, cwd=workspace, stdin=stdin, timeout=180,
            )
            step_out["stdout"] = raw.get("stdout", "")
            step_out["stderr"] = raw.get("stderr", "")
            step_out["exit_code"] = raw.get("exit_code", -1)
            step_out["success"] = bool(raw.get("success")) and int(raw.get("exit_code", -1)) == 0
            if not step_out["success"]:
                step_out["error"] = (
                    raw.get("error") or raw.get("stderr") or f"git exited with code {step_out['exit_code']}"
                )
        except Exception as e:
            step_out["error"] = str(e)
            step_out["success"] = False

        if not step_out["success"]:
            all_ok = False
        steps.append(step_out)

    lines = [f"**{spec['summary']}**", ""]
    for s in steps:
        icon = "[ok]" if s.get("success") else "[fail]"
        lines.append(f"{icon} `{s['command']}`")
        if s.get("stdout"):
            lines.append(s["stdout"].strip()[:2000])
        if s.get("stderr"):
            lines.append(s["stderr"].strip()[:500])
        if s.get("error"):
            lines.append(str(s["error"]))

    return {
        "handled": True,
        "success": all_ok,
        "message": "\n".join(lines),
        "steps": steps,
        "summary": spec["summary"],
    }


__all__ = ["parse_agent_intent", "run_agent_action"]
