from __future__ import annotations

import asyncio
import logging

from src.components.config import get_settings
from src.components.db import graph_session

_log = logging.getLogger("hivemind.scheduler")

# In-server housekeeping: no cron, no external runner — the hive keeps itself tidy as long as
# it is up. The loop only WAKES hourly; whether an org is due is decided from the moment of
# its last run stored on the org, so a restart neither skips a day nor repeats one.
CHECK_EVERY_S = 3600
FIRST_CHECK_AFTER_S = 120   # let startup (seed, model warmup) finish first


def run_due_once() -> list[dict]:
    """One pass: prune every org that is due. Blocking (Neo4j) — call it off the event loop."""
    from src.services import curation_service
    with graph_session() as session:
        return curation_service.prune_due_orgs(session)


async def housekeeping_loop() -> None:
    await asyncio.sleep(FIRST_CHECK_AFTER_S)
    while True:
        try:
            for res in await asyncio.to_thread(run_due_once):
                _log.info("daily prune: org %s — %d expired, %d unused world-knowledge archived",
                          res["org_uid"], res["expired"], res["unused_world_knowledge"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - housekeeping must never take the server down
            _log.warning("daily prune failed: %s", exc)
        await asyncio.sleep(CHECK_EVERY_S)


def start() -> asyncio.Task | None:
    if not get_settings().PRUNE_AUTO_ENABLED:
        _log.info("daily prune disabled (PRUNE_AUTO_ENABLED=false)")
        return None
    return asyncio.create_task(housekeeping_loop(), name="nectar-housekeeping")
