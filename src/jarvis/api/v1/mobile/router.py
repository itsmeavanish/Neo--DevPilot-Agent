from fastapi import APIRouter
from . import system, git, ai, agent_stream, external_agents
from . import ai_models

router = APIRouter()

router.include_router(system.router, tags=["Mobile - System"])
router.include_router(git.router, tags=["Mobile - Git"])
router.include_router(ai.router, tags=["Mobile - AI"])
router.include_router(ai_models.router, tags=["Mobile - AI"])
router.include_router(agent_stream.router, tags=["Mobile - Agent"])
router.include_router(external_agents.router, tags=["Mobile - External Agents"])

__all__ = ["router"]
