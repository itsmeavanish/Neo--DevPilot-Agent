"""
Run retention: how long a Run is kept, and the sweep that enforces it.

The policy is one setting, `JARVIS_RUN_RETENTION_DAYS` (30 by default). The
sweep is a lifespan task beside the agent heartbeat: once when the server
starts, then once a day. What "old" means — and why the clock is `updated_at`
— is `RunRepository.prune`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from jarvis.core.logging import get_logger
from jarvis.storage.database import default_database
from jarvis.storage.runs import RunRepository

logger = get_logger("jarvis.storage.run_retention")

#: How often the sweep runs after the one at startup.
RUN_RETENTION_INTERVAL = timedelta(days=1)

__all__ = [
    "RUN_RETENTION_INTERVAL",
    "prune_runs",
    "retention_loop",
    "retention_period",
]


def retention_period() -> timedelta:
    """The configured policy: how long a run is kept after it last changed.

    Not named after this module: `jarvis.storage` re-exports what it uses,
    and a function called `run_retention` there replaced the module under
    the same name.
    """
    from jarvis.config import get_settings

    return timedelta(days=get_settings().run_retention_days)


def prune_runs(*, now: datetime | None = None) -> int:
    """One sweep of the configured data dir, by the configured policy.
    Returns how many runs it removed."""
    return RunRepository(default_database()).prune(older_than=retention_period(), now=now)


async def _sweep_off_the_loop() -> int:
    """The sweep, in a worker thread: a DELETE that cascades through three
    tables must not stall the event loop it is scheduled from."""
    return await asyncio.to_thread(prune_runs)


async def retention_loop(
    *,
    interval: timedelta = RUN_RETENTION_INTERVAL,
    sweep: Callable[[], Awaitable[int]] = _sweep_off_the_loop,
) -> None:
    """
    Sweep now, then every `interval`, until cancelled. A sweep that raises is
    logged and the next one still runs: housekeeping must never take the
    server down, and a locked database at startup is not a reason to stop
    trying.

    `sweep` is injectable so the loop's own behaviour — that it repeats, and
    that it survives a failure — can be tested without waiting a day.
    """
    while True:
        try:
            pruned = await sweep()
            if pruned:
                logger.info("Run retention removed %d run(s)", pruned)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Run retention sweep failed", exc_info=True)
        await asyncio.sleep(interval.total_seconds())
