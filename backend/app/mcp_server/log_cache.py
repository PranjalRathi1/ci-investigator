"""Small in-process cache for downloaded job logs, so repeat tool calls don't re-download.

Keyed by (owner, repo, job_id): a job id is unique on GitHub, but keying on the
repo too means a log is only ever served for the repo it was downloaded from.
Least recently used entries are dropped past MAX_ENTRIES (logs can be large).
"""

from collections import OrderedDict

MAX_ENTRIES = 32


class LogCache:
    def __init__(self, max_entries: int = MAX_ENTRIES):
        self._max_entries = max_entries
        self._logs: OrderedDict[tuple[str, str, int], str] = OrderedDict()
        self.downloads = 0
        self.hits = 0

    async def get(self, gh, owner: str, repo: str, job_id: int) -> str:
        key = (owner.lower(), repo.lower(), int(job_id))
        if key in self._logs:
            self._logs.move_to_end(key)
            self.hits += 1
            return self._logs[key]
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
