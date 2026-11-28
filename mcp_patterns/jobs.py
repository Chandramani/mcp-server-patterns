"""Work that outlives the request that started it.

A tool call should return quickly. Work that takes minutes is started as a job:
the tool returns a job id at once, the work carries on in the background, and
the client checks back or subscribes to the job's resource for updates.

The MCP specification's task support moved to an extension that the Python SDK
doesn't implement yet, so this is the pattern to use meanwhile: start, poll or
subscribe, fetch the result, cancel. It is deliberately small and in memory. A
server with more than one process needs a shared store and queue instead.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import anyio
from anyio.abc import TaskGroup

Work = Callable[["Job"], Awaitable[dict]]
OnChange = Callable[["Job"], Awaitable[None]]
FINISHED = ("succeeded", "failed", "cancelled")


class JobError(ValueError):
    """A problem the caller can fix, such as an unknown job id."""


@dataclass
class Job:
    id: str
    kind: str
    status: str = "queued"           # queued, running, succeeded, failed, cancelled
    progress: float = 0.0            # 0 to 1
    message: str = ""
    result: dict | None = None
    error: str | None = None
    created: float = field(default_factory=time.time)
    finished: float | None = None
    _scope: anyio.CancelScope | None = field(default=None, repr=False)
    _on_change: OnChange | None = field(default=None, repr=False)

    @property
    def uri(self) -> str:
        return f"jobs://{self.id}"

    def public(self) -> dict:
        return {"id": self.id, "kind": self.kind, "status": self.status, "progress": round(self.progress, 3),
                "message": self.message, "result": self.result, "error": self.error, "uri": self.uri}

    async def update(self, progress: float, message: str = "") -> None:
        """Called by the work to report how far it has got."""
        self.progress, self.message = max(self.progress, min(progress, 1.0)), message
        if self._on_change:
            await self._on_change(self)


class JobManager:
    def __init__(self, on_change: OnChange | None = None, max_running: int = 4, keep_finished: int = 50):
        self.jobs: dict[str, Job] = {}
        self.on_change = on_change
        self.max_running = max_running
        self.keep_finished = keep_finished
        self.task_group: TaskGroup | None = None   # set when the server starts

    def start(self, kind: str, work: Work) -> Job:
        if self.task_group is None:
            raise RuntimeError("The job manager has not been started.")
        if sum(job.status in ("queued", "running") for job in self.jobs.values()) >= self.max_running:
            raise JobError(f"{self.max_running} jobs are already running. Wait for one to finish or cancel one.")
        job = Job(id=secrets.token_urlsafe(8), kind=kind, _on_change=self.on_change)
        self.jobs[job.id] = job
        self._forget_old()
        self.task_group.start_soon(self._run, job, work)
        return job

    async def _run(self, job: Job, work: Work) -> None:
        with anyio.CancelScope() as scope:
            job._scope = scope
            job.status = "running"
            await self._changed(job)
            try:
                job.result = await work(job)
                job.status, job.progress = "succeeded", 1.0
            except Exception as error:  # the job failed; the server carries on
                job.status, job.error = "failed", f"{type(error).__name__}: {error}"
        if scope.cancelled_caught or scope.cancel_called:
            job.status = "cancelled"
        job.finished = time.time()
        with anyio.CancelScope(shield=True):   # the final status must go out even during shutdown
            await self._changed(job)

    async def _changed(self, job: Job) -> None:
        if self.on_change:
            await self.on_change(job)

    def get(self, job_id: str) -> Job:
        if job_id not in self.jobs:
            raise JobError(f"No job with id {job_id!r}. It may have finished long ago and been cleared.")
        return self.jobs[job_id]

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.status not in FINISHED and job._scope:
            job._scope.cancel()
        return job

    def _forget_old(self) -> None:
        finished = sorted((job for job in self.jobs.values() if job.status in FINISHED), key=lambda j: j.finished or 0)
        for job in finished[:max(0, len(finished) - self.keep_finished)]:
            del self.jobs[job.id]
