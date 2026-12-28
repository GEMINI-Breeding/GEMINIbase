"""Exports and imports that carry files take minutes: they run in a thread of
the API and report how far they are. One API process, so a dict is enough;
a restart forgets them (the bundle in storage, or the files imported so far,
stay: running the import again adds the rest)."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Callable

logger = logging.getLogger(__name__)

_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_KEEP_S = 24 * 3600


class Progress:
    def __init__(self, job: dict):
        self.job = job

    def __call__(self, stage: str, done: int = 0, total: int = 0, **extra) -> None:
        with _lock:
            self.job.update(stage=stage, done=done, total=total, updated=time.time(), **extra)


def start(kind: str, fn: Callable[[Progress], dict]) -> dict:
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "kind": kind, "status": "running", "stage": "starting", "done": 0, "total": 0,
           "started": time.time(), "updated": time.time(), "result": None, "error": None}
    with _lock:
        now = time.time()
        for k in [k for k, j in _jobs.items() if j["status"] != "running" and now - j["updated"] > _KEEP_S]:
            _jobs.pop(k, None)
        _jobs[job_id] = job

    def run():
        try:
            result = fn(Progress(job))
            with _lock:
                job.update(status="done", result=result, updated=time.time())
        except Exception as e:  # noqa: BLE001 - reported to the caller
            logger.exception("bundle %s failed", kind)
            with _lock:
                job.update(status="failed", error=str(e), updated=time.time())

    threading.Thread(target=run, name=f"bundle-{kind}-{job_id}", daemon=True).start()
    return status(job_id)


def status(job_id: str) -> dict | None:
    with _lock:
        j = _jobs.get(job_id)
        return None if j is None else dict(j)
