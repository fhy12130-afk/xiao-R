"""Async single-writer queue for SQLite.

SQLite in WAL mode allows readers to proceed while a writer commits, but it
still has one writer at a time.  Calling ``sqlite3`` directly from several
async tasks therefore makes transient ``database is locked`` failures likely.
``AsyncSQLiteWriter`` owns one connection and one worker task; every mutation
is queued and committed in order.  Reads can use separate short-lived
connections and do not block one another in WAL mode.

The interface is intentionally small and framework-neutral.  Existing
synchronous code can keep using its current connection (for example the v0.2
``Core.handle_message``); new async paths call ``execute``/``run`` on this
queue.  ``transaction`` lets a caller group several SQL statements into one
atomic queue item without exposing the writer connection to other tasks.
"""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence, TypeVar

from core.migrations import connect, migrate


T = TypeVar("T")
WriteOperation = Callable[[sqlite3.Connection], T]


class WriterClosedError(RuntimeError):
    """Raised when a write is submitted after the worker has stopped."""


class WriterNotStartedError(RuntimeError):
    """Raised when a caller attempts to stop/flush an unstarted writer."""


@dataclass
class _Request:
    operation: WriteOperation[Any]
    future: asyncio.Future[Any]


_STOP = object()


class AsyncSQLiteWriter:
    """Serialize SQLite writes through one asyncio queue.

    Parameters
    ----------
    db_path:
        Database path.  M1 migrations run before the worker starts.
    queue_size:
        Maximum queued writes.  A bounded queue applies back-pressure instead
        of allowing an accidental producer loop to consume unbounded memory.
    auto_start:
        Start lazily on first write by default.  Explicit ``start`` or an
        ``async with`` block is preferred for service lifecycles.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        queue_size: int = 1000,
        auto_start: bool = True,
    ) -> None:
        if queue_size <= 0:
            raise ValueError("queue_size must be positive")
        self.db_path = Path(db_path).expanduser()
        self.queue_size = queue_size
        self.auto_start = auto_start
        self._queue: asyncio.Queue[_Request | object] | None = None
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        self._closing = False
        self._started = False
        self._start_lock: asyncio.Lock | None = None
        self._stop_lock: asyncio.Lock | None = None
        self._enqueue_lock: asyncio.Lock | None = None

    @property
    def started(self) -> bool:
        return self._started and self._worker is not None and not self._worker.done()

    @property
    def closed(self) -> bool:
        return self._closed

    async def start(self) -> "AsyncSQLiteWriter":
        """Run migrations, enable WAL, and start the single worker."""

        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._closed:
                raise WriterClosedError("writer has been closed")
            if self.started:
                return self
            if self._started and self._worker is not None and self._worker.done():
                # A worker that unexpectedly crashed must not be silently
                # replaced; callers need to see the original exception from
                # ``flush``/writes.
                exc = self._worker.exception()
                raise RuntimeError("SQLite writer worker stopped unexpectedly") from exc
            # Migrations use a short-lived synchronous connection before the
            # queue starts.  They are idempotent and safe to call for every
            # process.
            migrate(self.db_path)
            self._queue = asyncio.Queue(maxsize=self.queue_size)
            self._stop_lock = asyncio.Lock()
            self._enqueue_lock = asyncio.Lock()
            self._closing = False
            self._worker = asyncio.create_task(self._run(), name="abs-sqlite-writer")
            self._started = True
            return self

    async def stop(self) -> None:
        """Drain queued writes and close the worker connection."""

        if not self._started:
            # Shutdown hooks commonly run even when startup failed.  Treating
            # this as an idempotent no-op keeps cleanup safe and leaves a
            # manually-started writer usable afterwards.
            return
        if self._closed:
            return
        assert self._queue is not None and self._worker is not None
        assert self._stop_lock is not None
        assert self._enqueue_lock is not None
        async with self._stop_lock:
            if self._closed:
                return
            # A sentinel is placed after all currently queued requests, so the
            # worker drains them before shutting down.
            async with self._enqueue_lock:
                self._closing = True
                try:
                    await self._queue.put(_STOP)
                except BaseException:
                    self._closing = False
                    raise
            try:
                await self._worker
            finally:
                self._closed = True

    async def __aenter__(self) -> "AsyncSQLiteWriter":
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.stop()

    async def run(self, operation: WriteOperation[T]) -> T:
        """Run an arbitrary synchronous operation on the writer connection."""

        if self.auto_start and not self._started:
            await self.start()
        if not self._started or self._queue is None:
            raise WriterNotStartedError("writer has not been started")
        if self._closed or self._closing:
            raise WriterClosedError("writer has been closed")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[T] = loop.create_future()
        assert self._enqueue_lock is not None
        async with self._enqueue_lock:
            if self._closed or self._closing:
                raise WriterClosedError("writer has been closed")
            await self._queue.put(_Request(operation=operation, future=future))
        return await future

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> "_CursorResult":
        """Execute one statement and commit it in queue order."""

        def operation(conn: sqlite3.Connection) -> sqlite3.Cursor:
            # Do not return sqlite3.Cursor outside the worker: it owns the
            # connection and becomes invalid after the next queued request.
            cursor = conn.execute(sql, tuple(params))
            return _CursorResult(cursor.rowcount, cursor.lastrowid, cursor.description)

        return await self.run(operation)

    async def executemany(
        self,
        sql: str,
        seq_of_params: Iterable[Sequence[Any]],
    ) -> "_CursorResult":
        """Execute many parameter sets as one committed queue item."""

        values = [tuple(params) for params in seq_of_params]

        def operation(conn: sqlite3.Connection) -> _CursorResult:
            cursor = conn.executemany(sql, values)
            return _CursorResult(cursor.rowcount, cursor.lastrowid, cursor.description)

        return await self.run(operation)

    async def transaction(self, operation: WriteOperation[T]) -> T:
        """Run ``operation`` atomically, committing or rolling back once."""

        def atomic(conn: sqlite3.Connection) -> T:
            try:
                conn.execute("BEGIN")
                result = operation(conn)
                if inspect.isawaitable(result):
                    raise TypeError("transaction operation must be synchronous")
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise

        return await self.run(atomic)

    async def flush(self) -> None:
        """Wait until all writes submitted before this call have committed."""

        await self.run(lambda conn: None)

    async def read(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run a read operation on a short-lived WAL reader connection."""

        # Ensure a schema exists even when the writer is configured with
        # ``auto_start=False`` and a caller reads before its first write.
        if not self._started:
            migrate(self.db_path)

        def read_sync() -> T:
            conn = connect(self.db_path, readonly=True)
            try:
                result = operation(conn)
                if inspect.isawaitable(result):
                    raise TypeError("read operation must be synchronous")
                return result
            finally:
                conn.close()

        # ``sqlite3`` calls are short and the GIL is released for I/O.  The
        # default executor keeps an async endpoint responsive on large reads.
        return await asyncio.to_thread(read_sync)

    async def _run(self) -> None:
        assert self._queue is not None
        conn = connect(self.db_path)
        try:
            while True:
                request = await self._queue.get()
                try:
                    if request is _STOP:
                        return
                    assert isinstance(request, _Request)
                    try:
                        result = request.operation(conn)
                        if inspect.isawaitable(result):
                            raise TypeError("write operation must be synchronous")
                        conn.commit()
                    except BaseException as exc:
                        conn.rollback()
                        if not request.future.done():
                            request.future.set_exception(exc)
                    else:
                        if not request.future.done():
                            request.future.set_result(result)
                finally:
                    self._queue.task_done()
        finally:
            conn.close()


@dataclass(frozen=True)
class _CursorResult:
    """Safe subset of cursor metadata returned by ``execute``."""

    rowcount: int
    lastrowid: int | None
    description: Any


__all__ = ["AsyncSQLiteWriter", "WriterClosedError", "WriterNotStartedError"]
