"""Database wrapper — one writer coroutine, concurrent readers.

Callers use :meth:`Database.read` for SELECTs and :meth:`Database.write` for
mutations. Write is a coroutine call that funnels work through a single
serialized queue. An immediate transaction reserves SQLite's writer before
callbacks read, including when another process or cache writes the same file.

Batched commits (C3): when multiple writes are already queued at the moment
the writer loop wakes up, they are run inside a single transaction and
committed once. Each queued ``fn`` is wrapped in its own SAVEPOINT so a
single bad write does not fail its neighbours; only the whole-transaction
commit at the tail is shared. This trades N fsyncs for 1 in the fan-out
hot path (100-shard image-undistort fan-out issues ~5 writes/shard through
this queue) without changing write ordering or per-``fn`` error semantics.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

import aiosqlite

from hololab.persistence.migrations import apply_migrations

T = TypeVar("T")

# Cap on writes per commit. High enough to swallow a 100-shard fan-out's
# phase-1 register_many + create_many burst; low enough that a runaway
# writer can't hold a single transaction open indefinitely (each batch is
# still bounded by the queue snapshot at loop wake-up).
_MAX_WRITER_BATCH = 128
_MAX_IDLE_READERS = 8
# Raise SQLite's synchronous autocheckpoint threshold from 1000 pages (4 MB)
# to 16384 pages (64 MB) so multi-hundred-KB snapshot writes do not block the
# hot write queue for seconds on every 3rd-4th commit. A background PASSIVE
# checkpointer flushes the WAL once it crosses 4 MB without blocking readers
# or writers.
_WAL_AUTOCHECKPOINT_PAGES = 16384
_WAL_BACKGROUND_THRESHOLD_BYTES = 4 * 1024 * 1024
_WAL_URGENT_THRESHOLD_BYTES = 16 * 1024 * 1024
_WAL_QUIET_WINDOW_SECONDS = 1.0


class Database:
    """One SQLite database, WAL mode, single-writer queue."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._writer_conn: aiosqlite.Connection | None = None
        self._writer_task: asyncio.Task[None] | None = None
        # (fn, future). fn is a callable taking the writer connection.
        self._writer_queue: asyncio.Queue[
            tuple[
                Callable[[aiosqlite.Connection], Awaitable[Any]],
                asyncio.Future[Any],
            ]
        ] = asyncio.Queue()
        self._closed = False
        self._readers: dict[aiosqlite.Connection, asyncio.Future[Any]] = {}
        self._reader_closers: dict[aiosqlite.Connection, asyncio.Task[None]] = {}
        self._idle_readers: list[aiosqlite.Connection] = []
        self._mutation_condition = asyncio.Condition()
        self._active_writes = 0
        self._exclusive_waiters = 0
        self._mutation_owner: asyncio.Task | None = None
        self._cleanup_lock = asyncio.Lock()
        self._cleanup_owner: asyncio.Task | None = None
        self._checkpoint_event = asyncio.Event()
        self._checkpoint_task: asyncio.Task[None] | None = None
        self._checkpoint_inflight: asyncio.Future[None] | None = None
        self._last_write_ts = 0.0

    @asynccontextmanager
    async def artifact_cleanup(self):
        """Serialize cleanup operations without blocking node logs or ACKs."""
        task = asyncio.current_task()
        if self._cleanup_owner is task:
            yield
            return
        async with self._cleanup_lock:
            self._cleanup_owner = task
            try:
                yield
            finally:
                self._cleanup_owner = None

    @asynccontextmanager
    async def artifact_mutation(self):
        """Exclude new references during deletion planning/claiming and commit.

        All gateway writes enter the shared side of this barrier. Ordinary
        writes still queue concurrently (and retain commit batching). A delete
        drains admitted writes, then records durable cleanup claims or commits
        tombstones and membership removal. Never hold this across node RPCs:
        node progress/log writes must drain so their later ACK can be read.
        Claims fence new references while RPC is in flight. Own writes reenter.
        This is a single-gateway coordination mechanism, like the writer queue.
        """
        task = asyncio.current_task()
        if self._mutation_owner is task:
            yield
            return
        async with self._mutation_condition:
            self._exclusive_waiters += 1
            try:
                await self._mutation_condition.wait_for(
                    lambda: self._mutation_owner is None and self._active_writes == 0
                )
                self._mutation_owner = task
            finally:
                self._exclusive_waiters -= 1
                self._mutation_condition.notify_all()
        try:
            yield
        finally:
            async with self._mutation_condition:
                self._mutation_owner = None
                self._mutation_condition.notify_all()

    async def open(self) -> None:
        """Open connections, enable WAL, and apply migrations."""

        self._path.parent.mkdir(parents=True, exist_ok=True)

        self._writer_conn = await aiosqlite.connect(self._path)
        # WAL is persistent for the database. Readers own separate connections;
        # sharing one would also share snapshots held by unfinished SELECTs.
        for pragma in (
            "journal_mode=WAL",
            "foreign_keys=ON",
            "synchronous=NORMAL",
            f"wal_autocheckpoint={_WAL_AUTOCHECKPOINT_PAGES}",
        ):
            async with self._writer_conn.execute(f"PRAGMA {pragma}"):
                pass

        await apply_migrations(self._writer_conn)

        # Start the serialized writer loop.
        self._writer_task = asyncio.create_task(self._writer_loop(), name="hololab-db-writer")
        if str(self._path) != ":memory:":
            self._checkpoint_task = asyncio.create_task(
                self._checkpoint_loop(), name="hololab-db-wal-checkpoint"
            )

    async def close(self) -> None:
        """Drain the writer queue and close both connections."""

        if self._closed:
            return
        self._closed = True

        if self._checkpoint_task is not None:
            self._checkpoint_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._checkpoint_task
            self._checkpoint_task = None
        if self._checkpoint_inflight is not None:
            with contextlib.suppress(Exception):
                await self._checkpoint_inflight
            self._checkpoint_inflight = None

        if self._writer_task is not None:
            await self._writer_queue.put(
                (self._sentinel_stop, asyncio.get_event_loop().create_future())
            )
            await self._writer_task

        # Background requests may still hold read contexts at shutdown. Drain
        # their connections before the event loop (and worker callbacks) stops.
        idle = self._idle_readers[:]
        self._idle_readers.clear()
        await asyncio.gather(
            *(self._close_reader(conn) for conn in list(self._readers)),
            *(conn.close() for conn in idle),
        )
        if self._writer_conn is not None:
            await self._writer_conn.close()

    @staticmethod
    async def _sentinel_stop(_conn: aiosqlite.Connection) -> None:  # pragma: no cover
        # Sentinel for the writer loop; the loop breaks out before calling this.
        return None

    def _wal_size_bytes(self) -> int:
        try:
            return os.path.getsize(f"{self._path}-wal")
        except OSError:
            return 0

    def _run_passive_checkpoint(self) -> None:
        conn = sqlite3.connect(self._path, timeout=0.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    async def _checkpoint_loop(self) -> None:
        """Flush WAL frames off the hot write path without blocking readers/writers."""
        while not self._closed:
            await self._checkpoint_event.wait()
            self._checkpoint_event.clear()
            if self._closed:
                break
            wal_bytes = self._wal_size_bytes()
            if wal_bytes < _WAL_BACKGROUND_THRESHOLD_BYTES:
                continue
            if wal_bytes < _WAL_URGENT_THRESHOLD_BYTES:
                for _ in range(3):
                    await asyncio.sleep(_WAL_QUIET_WINDOW_SECONDS)
                    if self._closed:
                        return
                    if time.monotonic() - self._last_write_ts >= _WAL_QUIET_WINDOW_SECONDS:
                        break
                    if self._wal_size_bytes() >= _WAL_URGENT_THRESHOLD_BYTES:
                        break
            if self._closed:
                break
            if self._wal_size_bytes() >= _WAL_BACKGROUND_THRESHOLD_BYTES:
                fut = asyncio.ensure_future(asyncio.to_thread(self._run_passive_checkpoint))
                self._checkpoint_inflight = fut
                try:
                    await asyncio.shield(fut)
                finally:
                    if self._checkpoint_inflight is fut and fut.done():
                        self._checkpoint_inflight = None

    async def _writer_loop(self) -> None:
        """Drain queued writes against the writer connection, batching commits.

        On each loop iteration we block for the next write, then greedily
        drain every write already sitting in the queue (up to
        ``_MAX_WRITER_BATCH``). All drained writes run inside one explicit
        transaction and share a single ``commit`` — replacing N fsyncs with
        1 during bursty phases (e.g. fan-out phase-1). Each write is
        wrapped in its own SAVEPOINT so a single ``fn`` failing rolls back
        just that write's effects; its neighbours proceed normally.

        Ordering is preserved: writes execute in the same order the queue
        yielded them, exactly as before. A caller that awaits its own
        future does not observe out-of-order commits — the batch commit
        completes before any of the batch's futures are fulfilled.
        """

        assert self._writer_conn is not None
        conn = self._writer_conn
        while True:
            first = await self._writer_queue.get()
            batch: list[
                tuple[Callable[[aiosqlite.Connection], Awaitable[Any]], asyncio.Future[Any]]
            ] = [first]
            # Drain everything already queued without waiting. If the
            # queue is empty this loop exits immediately, degrading to
            # the pre-batch case (batch of one).
            while len(batch) < _MAX_WRITER_BATCH:
                try:
                    batch.append(self._writer_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break

            # Split at the first sentinel if present — everything up to
            # it goes through the normal batch commit path; the sentinel
            # itself signals shutdown and anything after it stays queued
            # for the (never-taken) next iteration.
            stop_at: int | None = None
            for i, (fn, _) in enumerate(batch):
                if fn is self._sentinel_stop:
                    stop_at = i
                    break
            work = batch if stop_at is None else batch[:stop_at]

            if work:
                results = await self._execute_batch(conn, work)
                self._last_write_ts = time.monotonic()
                if self._checkpoint_task is not None:
                    self._checkpoint_event.set()
                # Fulfill futures in queue order. Any exception raised by
                # ``fn`` was captured per-savepoint; any exception from
                # the batch-wide commit is applied to every entry.
                for (_, fut), (result, exc) in zip(work, results, strict=True):
                    if fut.done():
                        continue
                    if exc is not None:
                        fut.set_exception(exc)
                    else:
                        fut.set_result(result)

            if stop_at is not None:
                _stop_fn, stop_fut = batch[stop_at]
                if not stop_fut.done():
                    stop_fut.set_result(None)
                break

    async def _execute_batch(
        self,
        conn: aiosqlite.Connection,
        work: list[tuple[Callable[[aiosqlite.Connection], Awaitable[Any]], asyncio.Future[Any]]],
    ) -> list[tuple[Any, BaseException | None]]:
        """Run every ``fn`` in ``work`` inside its own SAVEPOINT, then commit
        once. Returns a per-``fn`` list of ``(result, exception_or_None)`` —
        the caller fulfills the futures.

        BEGIN IMMEDIATE reserves the writer before any callback reads. A
        deferred SAVEPOINT can otherwise pin a WAL snapshot that a concurrent
        writer invalidates before the callback upgrades from reading to writing.
        An outer transaction also prevents RELEASE of the outermost savepoint
        from committing each callback separately.

        Per-write savepoints matter because a single write failing (e.g.
        integrity violation) must NOT poison its batch neighbours: we
        ``ROLLBACK TO`` that write's savepoint and continue. If the
        transaction cannot begin, roll back a savepoint or commit, every
        result receives the transaction error and the writer loop stays alive.
        """

        if len(work) == 1:
            fn, _future = work[0]
            try:
                async with conn.execute("BEGIN IMMEDIATE"):
                    pass
                result = await fn(conn)
                await conn.commit()
                return [(result, None)]
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    await conn.rollback()
                return [(None, exc)]

        results: list[tuple[Any, BaseException | None]] = []
        try:
            async with conn.execute("BEGIN IMMEDIATE"):
                pass
            for index, (fn, _future) in enumerate(work):
                savepoint = f"hlbatch_{index}"
                try:
                    async with conn.execute(f"SAVEPOINT {savepoint}"):
                        pass
                    result = await fn(conn)
                    async with conn.execute(f"RELEASE SAVEPOINT {savepoint}"):
                        pass
                    results.append((result, None))
                except BaseException as exc:
                    async with conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}"):
                        pass
                    async with conn.execute(f"RELEASE SAVEPOINT {savepoint}"):
                        pass
                    results.append((None, exc))

            await conn.commit()
        except Exception as exc:
            with contextlib.suppress(Exception):
                await conn.rollback()
            return [(None, exc)] * len(work)

        return results

    async def write(self, fn: Callable[[aiosqlite.Connection], Awaitable[T]]) -> T:
        """Enqueue a write and await its result.

        The callable receives an ``aiosqlite.Connection`` bound to the writer.
        Commit and rollback are handled by the loop; ``fn`` should NOT call
        commit itself.
        """

        if self._closed:
            raise RuntimeError("database is closed")
        from hololab.persistence.diagnostics import current

        metrics = current.get()
        started = time.perf_counter() if metrics is not None else 0
        owned = self._mutation_owner is asyncio.current_task()
        if not owned:
            async with self._mutation_condition:
                await self._mutation_condition.wait_for(
                    lambda: self._mutation_owner is None and self._exclusive_waiters == 0
                )
                self._active_writes += 1
        fut: asyncio.Future[T] = asyncio.get_event_loop().create_future()
        if metrics is not None:
            queued_at = time.perf_counter()
            metrics["write_admission_ms"] = (
                metrics.get("write_admission_ms", 0) + (queued_at - started) * 1000
            )
            original = fn

            async def measured(conn):
                entered = time.perf_counter()
                metrics["write_until_callback_ms"] = (
                    metrics.get("write_until_callback_ms", 0) + (entered - queued_at) * 1000
                )
                try:
                    return await original(conn)
                finally:
                    metrics["write_callback_ms"] = (
                        metrics.get("write_callback_ms", 0) + (time.perf_counter() - entered) * 1000
                    )

            fn = measured
        try:
            await self._writer_queue.put((fn, fut))
            # Cancellation must not release admission before the queued write
            # commits: otherwise a delete could plan against its old state.
            try:
                return await asyncio.shield(fut)
            except asyncio.CancelledError:
                await asyncio.shield(fut)
                raise
        finally:
            if metrics is not None:
                metrics["write_total_ms"] = (
                    metrics.get("write_total_ms", 0) + (time.perf_counter() - started) * 1000
                )
            if not owned:
                async with self._mutation_condition:
                    self._active_writes -= 1
                    self._mutation_condition.notify_all()

    async def _close_reader(self, conn: aiosqlite.Connection) -> None:
        opening = self._readers.get(conn)
        if opening is None:
            return
        closing = self._reader_closers.get(conn)
        if closing is None:

            async def close() -> None:
                try:
                    # Opening is shielded by read(); wait for it before close,
                    # including shutdown racing with an in-progress connect.
                    with contextlib.suppress(Exception):
                        await opening
                    await conn.close()
                finally:
                    self._readers.pop(conn, None)
                    self._reader_closers.pop(conn, None)

            closing = asyncio.create_task(close())
            self._reader_closers[conn] = closing
        await asyncio.shield(closing)

    @asynccontextmanager
    async def read(self):
        """Lease an isolated, consistent read snapshot for this context only.

        An unfinished SELECT pins a connection's WAL snapshot even when
        sqlite's ``in_transaction`` is false. A shared reader therefore lets
        unrelated requests hide newly committed rows from each other. Each
        context owns its connection (including nested reads), and closing it
        releases every cursor and transaction on success, error or cancellation.
        An explicit transaction keeps multi-query reads, such as recipe plus
        bindings, consistent without leaking their snapshot into another read.
        """
        if self._writer_conn is None or self._closed:
            raise RuntimeError("database is not open")
        pooled = self._idle_readers.pop() if self._idle_readers else None
        if pooled is not None:
            conn = pooled
            opening = asyncio.get_running_loop().create_future()
            opening.set_result(conn)
            self._readers[conn] = opening
        else:
            conn = aiosqlite.connect(self._path, isolation_level=None)
            opening = asyncio.ensure_future(conn)
            self._readers[conn] = opening
        reusable = False
        try:
            if pooled is None:
                await asyncio.shield(opening)
            if self._closed:
                raise RuntimeError("database is not open")
            from hololab.persistence.diagnostics import current, enabled, instrument_reader

            if (current.get() is not None or enabled()) and not getattr(
                conn, "_hl_instrumented", False
            ):
                instrument_reader(conn)
                conn._hl_instrumented = True
            if pooled is None:
                # Newly opened connection: configure pragmas and start fresh snapshot.
                async with conn.executescript(
                    "PRAGMA foreign_keys=ON; PRAGMA query_only=ON; BEGIN;"
                ):
                    pass
            else:
                # Reused clean idle connection: start a fresh isolated WAL snapshot.
                async with conn.execute("BEGIN"):
                    pass
            conn.row_factory = None
            yield conn
            reusable = True
        finally:
            if reusable and not self._closed and len(self._idle_readers) < _MAX_IDLE_READERS:
                try:
                    # Roll back the read transaction and reset row_factory so
                    # this idle connection never leaks state or pins a WAL snapshot.
                    conn.row_factory = None
                    async with conn.execute("ROLLBACK"):
                        pass
                    self._readers.pop(conn, None)
                    self._idle_readers.append(conn)
                except Exception:
                    await self._close_reader(conn)
            else:
                # Closing rolls back this read transaction and releases its cursors.
                await self._close_reader(conn)


async def open_database(path: Path) -> Database:
    """Convenience: construct and open a :class:`Database`."""

    db = Database(path)
    await db.open()
    return db
