"""
Mobile git/GitHub routes.

Security note: `/git/run` (arbitrary `git <text>` through a shell on the
BACKEND container) was removed — git runs on the *paired laptop* via the
agent channel. The `gh` subprocess fallbacks were removed too: on Render
there is no gh binary and no user session; GitHub auth comes from the token
store or from the paired laptop's `gh`.
"""

from fastapi import APIRouter
import aiohttp

from .models import (
    GitHubAuthStatus,
    GitHubLoginResponse,
    GitHubTokenRequest,
    GitHubTokenResponse,
)
from jarvis.devices import protocol
from jarvis.devices.agent_registry import get_agent_registry
from jarvis.core.logging import get_logger
from jarvis.auth.github_token_store import (
    clear_github_token as _clear_token_store,
    get_stored_github_token,
    get_stored_github_username,
    save_github_token,
)

logger = get_logger("jarvis.api.mobile.git")
router = APIRouter()


@router.get("/github/auth/status", response_model=GitHubAuthStatus)
async def get_github_auth_status(workspace_root: str | None = None):
    """Get GitHub authentication status.

    With no token in Settings, the paired laptop's `gh` is asked for its
    login — on the agent channel, as argv, inside the workspace given (an
    agent-channel command needs an approved cwd). The laptop gates `gh` on
    its `github_cli` grant; a refusal there is reported as not
    authenticated, with the command that fixes it.
    """
    token = get_stored_github_token()
    if token:
        return GitHubAuthStatus(
            authenticated=True,
            username=get_stored_github_username() or "Copilot User",
            message="Using GitHub token from Settings",
            has_token=True,
        )

    reg = get_agent_registry()
    agents = reg.list_agents()
    if agents:
        agent = agents[0]
        cwd = (workspace_root or "").strip() or None
        res = await reg.send_argv_to_agent(agent.device_id, ["gh", "auth", "token"], cwd=cwd, timeout=10)
        if res.get("error_type") in protocol.LAPTOP_REFUSALS:
            # Not granted, no approved folder, or no cwd at all: the laptop has
            # already said exactly what to do about it, for that laptop.
            return GitHubAuthStatus(
                authenticated=False,
                message=res.get("error") or "The paired laptop refused to run gh.",
                has_token=False,
            )
        if res.get("success") and res.get("stdout"):
            tok = res["stdout"].strip()
            if tok:
                user_res = await reg.send_argv_to_agent(
                    agent.device_id, ["gh", "api", "user", "--jq", ".login"], cwd=cwd, timeout=10,
                )
                username = user_res.get("stdout", "").strip() if user_res.get("success") else "Copilot User"
                save_github_token(tok, username)
                return GitHubAuthStatus(
                    authenticated=True,
                    username=username,
                    message="Authenticated using token synced from paired laptop",
                    has_token=True,
                )

    return GitHubAuthStatus(
        authenticated=False,
        message="Not authenticated. Add token in Settings, or run `gh auth login` on your paired laptop.",
        has_token=False,
    )


@router.post("/github/auth/login", response_model=GitHubLoginResponse)
async def github_login():
    """Explain how to authenticate — `gh auth login` is interactive and
    must run where the token lives: on the paired laptop."""
    return GitHubLoginResponse(
        success=True,
        message="To authenticate, run 'gh auth login' in a terminal on your paired laptop, or paste a Personal Access Token in Settings.",
        auth_url="https://github.com/login/device"
    )


@router.post("/github/auth/logout")
async def github_logout():
    """Logout from GitHub (clears the stored token)."""
    _clear_token_store()
    return {"success": True, "message": "Logged out from GitHub"}


@router.post("/github/token/set", response_model=GitHubTokenResponse)
async def set_github_token(request: GitHubTokenRequest):
    """Set GitHub Personal Access Token."""
    token = request.token.strip()
    if not token:
        return GitHubTokenResponse(success=False, message="Token cannot be empty")
    try:
        async with aiohttp.ClientSession() as session:
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            async with session.get("https://api.github.com/user", headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    username = data.get("login", "unknown")
                    save_github_token(token, username)
                    return GitHubTokenResponse(success=True, message=f"Token saved! Authenticated as @{username}.", username=username)
                elif resp.status == 401:
                    return GitHubTokenResponse(success=False, message="Invalid token.")
                else:
                    return GitHubTokenResponse(success=False, message=f"GitHub API error: {resp.status}")
    except Exception as e:
        return GitHubTokenResponse(success=False, message=f"Connection error: {str(e)}")


@router.get("/github/token/status", response_model=GitHubTokenResponse)
async def get_github_token_status():
    """Check if a GitHub token is configured."""
    token = get_stored_github_token()
    username = get_stored_github_username()
    if token:
        return GitHubTokenResponse(success=True, message=f"Token configured for @{username}", username=username)
    return GitHubTokenResponse(success=False, message="No token configured.")


@router.post("/github/token/clear")
async def clear_github_token():
    """Clear the stored GitHub token."""
    _clear_token_store()
    return {"success": True, "message": "Token cleared"}
