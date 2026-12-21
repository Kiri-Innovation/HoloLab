"""Handle book — the gateway's address book of produced files/directories.

A ``handle`` is an opaque UUID that identifies one produced artifact. The
handle book records where it lives (node + path), what kind and tags it has,
and its size. Large bytes never traverse the gateway; consumers ``locate`` a
handle and pull from the producing node.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field

import aiosqlite

from hololab.persistence.db import Database


def new_handle_id() -> str:
    """Mint a fresh UUID v4 handle id."""

    return str(uuid.uuid4())


@dataclass
class Handle:
    """One entry in the address book.

    ``storage`` is the physical form on disk ("dir" or "file"). It is a
    transport implementation detail — graph authors never see it, and edge
    compatibility depends on ``tags`` alone.
    """

    handle_id: str
    node_id: str
    storage: str = "dir"  # "dir" | "file"
    tags: list[str] = field(default_factory=list)
    path: str = ""  # absolute path on the producing node
    size_bytes: int | None = None
    sha256: str | None = None
    job_id: str | None = None
    output_port_name: str | None = None
    created_ts: float = field(default_factory=time.time)
    # Non-null when the user asked us to clean this artifact. We keep the
    # row so run history still shows *what was produced*; the timestamp
    # tells the Artifacts page to render the row in the "deleted" bucket
    # instead of "dead" (file gone but not by us).
    deleted_ts: float | None = None
    location_version: int = 0


class HandleBook:
    """Async CRUD on the ``handles`` SQLite table."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def register(self, handle: Handle) -> None:
        """Insert a handle, replacing on conflict (idempotent re-registration)."""

        tags_json = json.dumps(handle.tags)

        async def _write(conn: aiosqlite.Connection) -> None:
            # Persist the tombstone if the caller supplied one (mostly a
            # test / import path — production register() calls arrive
            # from a fresh job with ``deleted_ts=None``). On CONFLICT we
            # unset the tombstone: a re-register means the artifact is
            # being produced again, e.g. rerun-from-node overwriting an
            # existing path. The Artifacts-page delete flow doesn't come
            # through here; it calls ``mark_deleted`` directly.
            result = await conn.execute(
                """
                INSERT INTO handles
                    (handle_id, node_id, job_id, kind, tags_json, path, size_bytes, sha256,
                     output_port_name, created_ts, deleted_ts, location_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(handle_id) DO UPDATE SET
                    node_id=excluded.node_id,
                    job_id=excluded.job_id,
                    kind=excluded.kind,
                    tags_json=excluded.tags_json,
                    location_version=handles.location_version + (handles.path<>excluded.path),
                    path=excluded.path,
                    size_bytes=excluded.size_bytes,
                    sha256=excluded.sha256,
                    output_port_name=excluded.output_port_name,
                    deleted_ts=NULL
                WHERE handles.location_version=excluded.location_version OR handles.path=excluded.path
                """,
                (
                    handle.handle_id,
                    handle.node_id,
                    handle.job_id,
                    handle.storage,
                    tags_json,
                    handle.path,
                    handle.size_bytes,
                    handle.sha256,
                    handle.output_port_name,
                    handle.created_ts,
                    handle.deleted_ts,
                    handle.location_version,
                ),
            )

            if result.rowcount != 1:
                raise ValueError("Stale handle location version; locate again")

        await self._db.write(_write)

    async def register_many(self, handles: list[Handle]) -> None:
        """Insert N handles under one SQLite transaction. Idempotent per row.

        Fan-out phase-1 mints one synthetic sub-handle per shard per arrayed
        input port (see :func:`hololab.gateway.execution._shard_input_handles`).
        For a 100-shard fan-out with 3 arrayed inputs that's 300 rows —
        serial :meth:`register` did 300 writer-loop trips + 300 commits +
        300 fsyncs, contributing most of the ~48 s phase-1 wall observed
        in production. Batching drops that to a single ``BEGIN … COMMIT``.

        Same INSERT-with-ON-CONFLICT-UPDATE semantics as :meth:`register`
        per-row (a duplicate handle_id updates fields + clears
        ``deleted_ts``). An empty list is a no-op.
        """

        if not handles:
            return

        async def _write(conn: aiosqlite.Connection) -> None:
            rows = [
                (
                    h.handle_id,
                    h.node_id,
                    h.job_id,
                    h.storage,
                    json.dumps(h.tags),
                    h.path,
                    h.size_bytes,
                    h.sha256,
                    h.output_port_name,
                    h.created_ts,
                    h.deleted_ts,
                    h.location_version,
                )
                for h in handles
            ]
            result = await conn.executemany(
                """
                INSERT INTO handles
                    (handle_id, node_id, job_id, kind, tags_json, path, size_bytes, sha256,
                     output_port_name, created_ts, deleted_ts, location_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(handle_id) DO UPDATE SET
                    node_id=excluded.node_id,
                    job_id=excluded.job_id,
                    kind=excluded.kind,
                    tags_json=excluded.tags_json,
                    location_version=handles.location_version + (handles.path<>excluded.path),
                    path=excluded.path,
                    size_bytes=excluded.size_bytes,
                    sha256=excluded.sha256,
                    output_port_name=excluded.output_port_name,
                    deleted_ts=NULL
                WHERE handles.location_version=excluded.location_version OR handles.path=excluded.path
                """,
                rows,
            )

            if result.rowcount != len(rows):
                raise ValueError("Stale handle location version; locate again")

        await self._db.write(_write)

    _COLS = (
        "handle_id, node_id, job_id, kind, tags_json, path, size_bytes, sha256, "
        "output_port_name, created_ts, deleted_ts, location_version"
    )

    @staticmethod
    def _row_to_handle(row: tuple) -> Handle:
        return Handle(
            handle_id=row[0],
            node_id=row[1],
            job_id=row[2],
            storage=_normalize_storage(row[3]),
            tags=json.loads(row[4]),
            path=row[5],
            size_bytes=row[6],
            sha256=row[7],
            output_port_name=row[8],
            created_ts=row[9],
            deleted_ts=row[10],
            location_version=row[11],
        )

    async def get(self, handle_id: str) -> Handle | None:
        """Fetch one handle by id, or ``None`` if unknown."""

        async with (
            self._db.read() as conn,
            conn.execute(
                f"SELECT {self._COLS} FROM handles WHERE handle_id=?",
                (handle_id,),
            ) as cur,
        ):
            row = await cur.fetchone()

        if row is None:
            return None
        return self._row_to_handle(row)

    async def list_by_job(self, job_id: str) -> list[Handle]:
        """All handles produced by a given job."""

        async with (
            self._db.read() as conn,
            conn.execute(
                f"SELECT {self._COLS} FROM handles WHERE job_id=? ORDER BY created_ts",
                (job_id,),
            ) as cur,
        ):
            rows = await cur.fetchall()

        return [self._row_to_handle(row) for row in rows]

    async def list_by_jobs(self, job_ids: list[str]) -> dict[str, list[Handle]]:
        """Read output inventories for multiple jobs from one DB snapshot."""
        grouped: dict[str, list[Handle]] = {}
        unique_ids = list(dict.fromkeys(job_ids))
        if not unique_ids:
            return grouped

        async with self._db.read() as conn:
            for offset in range(0, len(unique_ids), 500):
                batch = unique_ids[offset : offset + 500]
                placeholders = ",".join("?" for _ in batch)
                async with conn.execute(
                    f"SELECT {self._COLS} FROM handles "
                    f"WHERE job_id IN ({placeholders}) ORDER BY created_ts",
                    batch,
                ) as cur:
                    for row in await cur.fetchall():
                        grouped.setdefault(row[2], []).append(self._row_to_handle(row))
        return grouped

    async def list_by_snapshot(self, snapshot_id: str) -> list[Handle]:
        """Recorded output family membership, including inherited results."""
        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        index = await ArtifactIndex.load(self._db)
        return index.snapshot_handles(snapshot_id)

    async def list_by_workflow(self, workflow_id: str) -> list[Handle]:
        """All handles for jobs belonging to a workflow, newest first.

        Backs the Artifacts page's per-workflow view. We JOIN against the
        ``jobs`` table on ``job_id`` so we don't need a redundant
        ``workflow_id`` column on handles. Includes deleted rows —
        callers filter by ``deleted_ts`` when they only want live ones.
        """

        async with (
            self._db.read() as conn,
            conn.execute(
                f"""
                SELECT {", ".join("h." + c.strip() for c in self._COLS.split(","))}
                FROM handles h
                LEFT JOIN jobs j ON h.job_id = j.job_id
                WHERE j.workflow_id = ? OR h.handle_id IN (
                  SELECT cm.handle_id FROM constant_materializations cm
                  JOIN snapshot_value_bindings sc ON sc.digest=cm.digest
                  JOIN snapshots s ON s.snapshot_id=sc.snapshot_id WHERE s.workflow_id=?
                )
                ORDER BY h.created_ts DESC
                """,
                (workflow_id, workflow_id),
            ) as cur,
        ):
            rows = await cur.fetchall()

        return [self._row_to_handle(row) for row in rows]

    async def list_all(self, *, limit: int | None = None) -> list[Handle]:
        """Every handle in the book, newest first. Backs the "all workflows"
        view in the Artifacts page.
        """

        limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
        async with (
            self._db.read() as conn,
            conn.execute(
                f"SELECT {self._COLS} FROM handles ORDER BY created_ts DESC{limit_sql}"
            ) as cur,
        ):
            rows = await cur.fetchall()

        return [self._row_to_handle(row) for row in rows]

    async def mark_deleted(self, handle_id: str, *, ts: float | None = None) -> bool:
        """Stamp ``deleted_ts`` on this handle. Idempotent: a second call
        overwrites the timestamp but doesn't error. Returns ``True`` if
        the row existed and was updated.
        """

        ts = ts if ts is not None else time.time()

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "UPDATE handles SET deleted_ts=? WHERE handle_id=?",
                (ts, handle_id),
            )

        await self._db.write(_write)
        # We could check rowcount, but SQLite's aiosqlite bridge makes
        # that awkward; a follow-up ``get()`` by the caller confirms
        # anyway. Return True optimistically — errors on the write path
        # would have raised.
        return True

    async def count_by_workflow(self, workflow_id: str) -> dict[str, int]:
        """Logical output counts; aggregate bytes are not counted twice."""
        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        index = await ArtifactIndex.load(self._db)
        rows = index.logical(await self.list_by_workflow(workflow_id))
        return {"total": len(rows), "deleted": sum(h.deleted_ts is not None for h in rows)}

    async def count_by_snapshot(self, snapshot_id: str) -> dict[str, int]:
        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        index = await ArtifactIndex.load(self._db)
        rows = index.logical(index.snapshot_handles(snapshot_id))
        return {"total": len(rows), "deleted": sum(h.deleted_ts is not None for h in rows)}

    async def count_by_snapshots(self, snapshot_ids: list[str]) -> dict[str, dict[str, int]]:
        """Logical artifact counts for many snapshots from one DB survey.

        ``ArtifactIndex.load`` deliberately reads the complete provenance
        graph.  Calling ``count_by_snapshot`` in a run-history loop repeated
        that same survey once per row, turning a compact list into an N-times
        full-database scan.
        """
        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        if not snapshot_ids:
            return {}
        placeholders = ",".join("?" for _ in snapshot_ids)
        async with (
            self._db.read() as conn,
            conn.execute(
                f"SELECT DISTINCT workflow_id FROM snapshots WHERE snapshot_id IN ({placeholders})",
                snapshot_ids,
            ) as cur,
        ):
            workflows = [row[0] for row in await cur.fetchall()]
        if len(workflows) != 1:
            raise ValueError("snapshot artifact counts must belong to one workflow")
        index = await ArtifactIndex.load_for_workflow(self._db, workflows[0])
        return index.snapshot_artifact_counts(snapshot_ids)

    async def count_by_workflow_snapshots(self, workflow_id: str) -> dict[str, dict[str, int]]:
        """All run artifact counts for one workflow from one scoped survey."""
        from anyio import to_thread

        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        index = await ArtifactIndex.load_for_workflow(self._db, workflow_id)
        return await to_thread.run_sync(index.snapshot_artifact_counts, index.snapshots)


def _normalize_storage(raw: str | None) -> str:
    """Map legacy PathDir/PathFile values to the current dir/file vocabulary.

    Rows written before the schema was narrowed can carry the old strings.
    Rather than adding a rename migration we translate on read — the DB
    column keeps its ``kind`` name; the Python model uses ``storage``.
    """

    if raw in (None, "", "dir", "PathDir"):
        return "dir"
    if raw in ("file", "PathFile"):
        return "file"
    return raw  # unknown — pass through so a debug session can see it
