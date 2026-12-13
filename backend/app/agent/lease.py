"""Which process runs an investigation: a lease in the investigations row (owner_id, heartbeat_at).

Found live: two processes on one database (a local server and a Render redeploy) both "recovered" the same
investigation at startup and ran it twice (duplicate diagnosis, patch and approval events). Now:

- OWNER_ID is random per process. Creating an investigation, approving its action and resuming it take the lease
  for this process (repo.create_investigation(owner_id=...), repo.claim_lease), atomically.
- While this process runs the investigation's graph task, ``hold`` refreshes heartbeat_at every
  HEARTBEAT_SECONDS from its own asyncio task, so CI polling waits inside the graph keep it alive too.
- When the task ends (finished, paused for approval, failed, shut down) the lease is released at once.
  Waiting for approval holds no lease: there is nothing running.
- Another process may take an investigation over only when the heartbeat is older than
  repo.LEASE_STALE_SECONDS (60 s) or released (repo.claim_lease, repo.mark_interrupted).
- If a heartbeat finds that the lease now belongs to someone else (this process stalled for over 60 s and was
  taken over), the graph task is cancelled, so two processes never keep writing to one investigation.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.db import repo

log = logging.getLogger(__name__)

OWNER_ID = uuid.uuid4().hex
HEARTBEAT_SECONDS = 10.0


@asynccontextmanager
async def hold(investigation_id: uuid.UUID) -> AsyncIterator[bool]:
    """Hold this investigation's lease for the body: yields True while held, or False (body should not run)
    when another live process holds it. The caller has normally claimed it already; a free lease is claimed here."""
    try:
        held = await repo.heartbeat(investigation_id, OWNER_ID) or \
            await repo.claim_lease(investigation_id, OWNER_ID) is not None
    except Exception:  # the database is unreachable: the body will fail on its own and record why
        log.warning("investigation %s: could not take the lease", investigation_id, exc_info=True)
        held = True
    if not held:
        log.warning("investigation %s is running in another process; not running it here", investigation_id)
        yield False
        return
    beat = asyncio.create_task(_beat(investigation_id, asyncio.current_task()), name=f"heartbeat-{investigation_id}")
    try:
        yield True
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
        try:
            await repo.release_lease(investigation_id, OWNER_ID)
        except Exception:  # not released: it goes stale in LEASE_STALE_SECONDS and can be taken then
            log.warning("investigation %s: could not release the lease", investigation_id, exc_info=True)


async def _beat(investigation_id: uuid.UUID, owner_task: asyncio.Task | None) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            alive = await repo.heartbeat(investigation_id, OWNER_ID)
        except Exception:  # a missed beat is fine: the lease only goes stale after several
            log.warning("investigation %s: heartbeat failed", investigation_id, exc_info=True)
            continue
        if not alive:
            log.warning("investigation %s: lease taken over by another process; stopping here", investigation_id)
            if owner_task is not None:
                owner_task.cancel()
            return
