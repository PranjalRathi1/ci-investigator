"""Small in-process cache for downloaded job logs, so repeat tool calls don't re-download.

Keyed by (owner, repo, job_id): a job id is unique on GitHub, but keying on the
repo too means a log is only ever served for the repo it was downloaded from.
Least recently used entries are dropped past MAX_ENTRIES (logs can be large).
A log that is being downloaded is not downloaded a second time: a concurrent request for it waits for the
same download (the evidence gate gathers several tests at once, and get_test_history reads many logs).
"""

import asyncio
from collections import OrderedDict

MAX_ENTRIES = 32


class LogCache:
    def __init__(self, max_entries: int = MAX_ENTRIES):
        self._max_entries = max_entries
        self._logs: OrderedDict[tuple[str, str, int], str] = OrderedDict()
        self._pending: dict[tuple[str, str, int], asyncio.Future] = {}
        self.downloads = 0
        self.hits = 0

    async def get(self, gh, owner: str, repo: str, job_id: int) -> str:
        key = (owner.lower(), repo.lower(), int(job_id))
        if key in self._logs:
            self._logs.move_to_end(key)
            self.hits += 1
            return self._logs[key]
        pending = self._pending.get(key)
        if pending is None:
            pending = self._pending[key] = asyncio.ensure_future(self._download(gh, owner, repo, job_id, key))
            pending.add_done_callback(lambda _done, k=key: self._pending.pop(k, None))  # a failure is retried later
        else:
            self.hits += 1
        return await asyncio.shield(pending)  # a waiter that is cancelled doesn't cancel the others' download

    async def _download(self, gh, owner: str, repo: str, job_id: int, key: tuple[str, str, int]) -> str:
        text = await gh.get_job_logs(owner, repo, job_id)
        self.downloads += 1
        self._logs[key] = text
        while len(self._logs) > self._max_entries:
            self._logs.popitem(last=False)
        return text

    def clear(self) -> None:
        self._logs.clear()
        self.downloads = 0
        self.hits = 0
