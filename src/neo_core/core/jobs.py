"""Asynchronous background subagent job manager with isolated contexts and notifications."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from neo_core.config import Settings
from neo_core.core.scheduler import ProactiveNotification

if TYPE_CHECKING:
    from neo_core.agent.loop import NeoAgent

logger = logging.getLogger(__name__)

_SUBAGENT_EXCLUDED_TOOLS: frozenset[str] = frozenset(
    {"spawn_background_job", "cancel_background_job"}
)
_MAX_RESULT_CHARS = 12_000


class JobStatus(StrEnum):
    """Lifecycle states of an asynchronous background subagent job."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class BackgroundJob:
    """Metadata and execution outcome for one asynchronous NEO task."""

    job_id: str
    title: str
    objective: str
    tier: str
    status: JobStatus = JobStatus.QUEUED
    notify_on_complete: bool = True
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None
    model_used: str = ""
    tools_used: list[str] = field(default_factory=list)
    result: str = ""
    error: str = ""

    def to_summary(self, *, include_result: bool = False) -> dict[str, Any]:
        """Serialize job state cleanly for tool responses and HTTP APIs."""
        data = asdict(self)
        data["status"] = self.status.value
        if not include_result:
            if len(self.result) > 400:
                data["result"] = self.result[:400] + "..."
        return data


class BackgroundJobManager:
    """Runs autonomous subagent tasks without blocking active chat turns."""

    def __init__(
        self,
        settings: Settings,
        agent: NeoAgent,
        *,
        on_notify: Callable[[ProactiveNotification], Awaitable[None]] | None = None,
    ) -> None:
        self._settings = settings
        self._agent = agent
        self._on_notify = on_notify
        self._tz = ZoneInfo(settings.timezone)
        self._sem = asyncio.Semaphore(settings.bg_max_concurrent_jobs)
        self._jobs: dict[str, BackgroundJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def _now_iso(self) -> str:
        return datetime.now(self._tz).isoformat()

    def spawn(
        self,
        *,
        title: str,
        objective: str,
        tier: str = "engineer",
        notify_on_complete: bool = True,
        project_slug: str | None = None,
    ) -> BackgroundJob:
        """Queue and start a background subagent task immediately."""
        clean_title = title.strip()
        clean_obj = objective.strip()
        if not clean_title:
            raise ValueError("Background job requires a non-empty title.")
        if not clean_obj:
            raise ValueError("Background job requires a non-empty objective.")

        normalized_tier = tier.strip().lower()
        if normalized_tier not in {"auto", "fast", "engineer", "local"}:
            raise ValueError(
                f"Invalid tier {tier!r}; allowed: auto, fast, engineer, local."
            )

        job_id = uuid.uuid4().hex[:12]
        job = BackgroundJob(
            job_id=job_id,
            title=clean_title[:120],
            objective=clean_obj,
            tier=normalized_tier,
            status=JobStatus.QUEUED,
            notify_on_complete=notify_on_complete,
            created_at=self._now_iso(),
        )
        self._jobs[job_id] = job
        self._prune_old_jobs()

        task = asyncio.create_task(self._run_job(job, project_slug), name=f"neo-bg-{job_id}")
        self._tasks[job_id] = task
        task.add_done_callback(lambda _t, jid=job_id: self._tasks.pop(jid, None))
        return job

    def _prune_old_jobs(self, keep_max: int = 100) -> None:
        if len(self._jobs) <= keep_max:
            return
        finished_ids = [
            jid
            for jid, job in self._jobs.items()
            if job.status in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
        ]
        for jid in finished_ids[: len(self._jobs) - keep_max]:
            self._jobs.pop(jid, None)

    async def _run_job(self, job: BackgroundJob, project_slug: str | None) -> None:
        started_perf = time.monotonic()
        try:
            async with self._sem:
                job.status = JobStatus.RUNNING
                job.started_at = self._now_iso()
                if project_slug:
                    await self._agent._store.set_project_session(
                        f"bg_{job.job_id}", project_slug
                    )
                prompt = (
                    f"[BACKGROUND JOB {job.job_id}: {job.title}]\n"
                    "Execute this objective autonomously and thoroughly. Return a concise, "
                    "factual summary with concrete findings, file paths, or verified outputs.\n\n"
                    f"OBJECTIVE:\n{job.objective}"
                )
                reply = await asyncio.wait_for(
                    self._agent.chat(
                        prompt,
                        session_id=f"bg_{job.job_id}",
                        channel="background",
                        requested_tier=job.tier,
                        exclude_tools=set(_SUBAGENT_EXCLUDED_TOOLS),
                    ),
                    timeout=self._settings.bg_job_timeout_seconds,
                )
                job.model_used = reply.model_used
                job.tools_used = list(reply.tools_used)
                text = reply.text or "(Sin salida textual)"
                job.result = (
                    text[:_MAX_RESULT_CHARS] + "\n... [truncated]"
                    if len(text) > _MAX_RESULT_CHARS
                    else text
                )
                job.status = JobStatus.COMPLETED
        except asyncio.CancelledError:
            job.status = JobStatus.CANCELLED
            job.error = "Cancelled by user or server shutdown."
            raise
        except TimeoutError:
            job.status = JobStatus.FAILED
            job.error = f"Timed out after {self._settings.bg_job_timeout_seconds}s."
        except Exception as exc:
            logger.warning("Background job %s failed: %s", job.job_id, exc)
            job.status = JobStatus.FAILED
            job.error = str(exc)
        finally:
            job.finished_at = self._now_iso()
            job.duration_ms = round((time.monotonic() - started_perf) * 1000)

        await self._maybe_notify(job)

    async def _maybe_notify(self, job: BackgroundJob) -> None:
        if not job.notify_on_complete or self._on_notify is None:
            return
        if job.status not in {JobStatus.COMPLETED, JobStatus.FAILED}:
            return
        status_label = "completado" if job.status == JobStatus.COMPLETED else "fallido"
        body = (
            job.result
            if job.status == JobStatus.COMPLETED
            else f"Error en tarea en segundo plano: {job.error}"
        )
        notif = ProactiveNotification(
            id=f"neo_job_{job.job_id}",
            kind="background_job",
            title=f"NEO | Trabajo {status_label}: {job.title}",
            body=body,
            created_at=job.finished_at or self._now_iso(),
        )
        try:
            await self._on_notify(notif)
        except Exception as exc:
            logger.warning("Failed emitting completion notification for %s: %s", job.job_id, exc)

    def get(self, job_id: str) -> BackgroundJob | None:
        """Retrieve a background job by ID."""
        return self._jobs.get(job_id.strip())

    def list_jobs(self, *, status: str = "all", limit: int = 20) -> list[BackgroundJob]:
        """List newest-first background jobs filtered by status."""
        cleaned = (status or "all").strip().lower()
        items = list(reversed(self._jobs.values()))
        if cleaned != "all":
            items = [j for j in items if j.status.value == cleaned]
        return items[: max(1, min(int(limit), 100))]

    def active_count(self) -> int:
        """Return number of currently queued or running background jobs."""
        return sum(
            1
            for j in self._jobs.values()
            if j.status in {JobStatus.QUEUED, JobStatus.RUNNING}
        )

    async def cancel(self, job_id: str) -> BackgroundJob | None:
        """Cancel a queued or running job by ID and await cleanup briefly."""
        job = self._jobs.get(job_id.strip())
        if job is None:
            return None
        task = self._tasks.get(job.job_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except (asyncio.CancelledError, TimeoutError):
                pass
        if job.status in {JobStatus.QUEUED, JobStatus.RUNNING}:
            job.status = JobStatus.CANCELLED
            job.error = job.error or "Cancelled by user."
            job.finished_at = job.finished_at or self._now_iso()
        return job

    async def shutdown(self) -> None:
        """Cancel all active background tasks during application shutdown."""
        pending = [t for t in self._tasks.values() if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
