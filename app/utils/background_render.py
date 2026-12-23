"""Work done ahead of the reviewer, without ever making them wait for it.

Spectrograms for the next clips and pages are prepared while nobody is waiting
for one: a job starts only when no request is being computed, the most useful
and newest jobs run first, and old jobs are dropped when the reviewer has moved
on. (A plain queue let a page of guesses hold up the clip just opened.)
"""

import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, Callable, Hashable

logger = logging.getLogger(__name__)

# Lower runs first.
PRIORITY_NEXT_CLIP = 0
PRIORITY_NEARBY_CLIP = 1
PRIORITY_THIS_PAGE = 2
PRIORITY_NEXT_PAGE = 3
MAX_PENDING_JOBS = 160


class BackgroundRenderer:
    def __init__(self, workers: int, *, max_pending: int = MAX_PENDING_JOBS):
        self._workers = max(1, int(workers))
        self._max_pending = max(1, int(max_pending))
        self._condition = threading.Condition()
        self._pending = {}
        self._running = set()
        self._foreground = 0
        self._sequence = 0
        self._batch = 0
        self._started = 0
        self._local = threading.local()

    def in_background(self) -> bool:
        """Whether the calling thread is one of this renderer's workers."""
        return bool(getattr(self._local, "worker", False))

    @contextmanager
    def foreground(self):
        """Hold back waiting jobs while somebody's request is being computed."""
        if self.in_background():
            yield
            return
        with self._condition:
            self._foreground += 1
        try:
            yield
        finally:
            with self._condition:
                self._foreground -= 1
                if self._foreground == 0:
                    self._condition.notify_all()

    def new_batch(self) -> int:
        """A number for jobs submitted together; later batches run first."""
        with self._condition:
            self._batch += 1
            return self._batch

    def submit(
        self,
        key: Hashable,
        job: Callable[[], Any],
        *,
        priority: int = PRIORITY_THIS_PAGE,
        batch: int = 0,
    ) -> bool:
        """Queue ``job`` unless the same one is running; one already waiting
        moves up when it has become more urgent. True for a new job."""
        with self._condition:
            if key in self._running:
                return False
            waiting = self._pending.pop(key, None)
            self._sequence += 1
            order = (priority, -batch, self._sequence)
            self._pending[key] = (min(order, waiting[0]) if waiting else order, job)
            while len(self._pending) > self._max_pending:
                del self._pending[max(self._pending, key=self._order)]
            if self._started < self._workers:
                self._started += 1
                threading.Thread(
                    target=self._work, name=f"render-ahead-{self._started}", daemon=True
                ).start()
            self._condition.notify_all()
            return waiting is None

    def _order(self, key: Hashable) -> tuple:
        return self._pending[key][0]

    def _next(self):
        key = min(self._pending, key=self._order)
        _order, job = self._pending.pop(key)
        self._running.add(key)
        return key, job

    def _work(self) -> None:
        self._local.worker = True
        while True:
            with self._condition:
                while not self._pending or self._foreground:
                    self._condition.wait()
                key, job = self._next()
            try:
                job()
            except Exception:
                logger.exception("Preparing a spectrogram ahead of time failed")
            finally:
                with self._condition:
                    self._running.discard(key)
                    self._condition.notify_all()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """For tests: wait until every job has run."""
        with self._condition:
            return self._condition.wait_for(lambda: not self._pending and not self._running, timeout)


background_renderer = BackgroundRenderer(max(1, min(2, (os.cpu_count() or 2) // 2)))
