"""Gateway-local per-workflow artifact storage roots, independent of workflow recipes.

Each override maps ``(workflow_id, node_id) -> artifact_root`` on that compute
node's local filesystem. Unconfigured pairs fall back to the node's default
``workspace_root``. Changes apply only to newly dispatched jobs; existing
artifacts remain readable and can be migrated separately via
``hololab artifacts migrate``.
"""

from __future__ import annotations

import posixpath
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictStr

from hololab.paths import validate_artifact_root_path
from hololab.persistence.db import Database


class ArtifactRootPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: int = Field(strict=True, ge=0)
    # Null clears a workflow's override on that node; absent keys are unchanged.
    roots: dict[StrictStr, StrictStr | None]


class ArtifactRootConflict(Exception):
    def __init__(self, current: dict[str, Any]):
        self.current = current
        super().__init__("artifact root revision changed")


class ArtifactRootStore:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    async def _read(conn, workflow_id: str) -> dict[str, Any]:
        rows = await conn.execute_fetchall(
            """SELECT COALESCE(r.revision, 0), a.node_id, a.artifact_root
               FROM workflows w
               LEFT JOIN workflow_artifact_root_revisions r USING (workflow_id)
               LEFT JOIN workflow_artifact_roots a USING (workflow_id)
               WHERE w.workflow_id=? ORDER BY a.node_id""",
            (workflow_id,),
        )
        if not rows:
            raise KeyError(workflow_id)
        return {
            "workflow_id": workflow_id,
            "revision": rows[0][0],
            "roots": {node_id: path for _, node_id, path in rows if node_id is not None},
        }

    async def get(self, workflow_id: str) -> dict[str, Any]:
        async with self.db.read() as conn:
            return await self._read(conn, workflow_id)

    async def get_for_node(self, workflow_id: str, node_id: str) -> str | None:
        async with (
            self.db.read() as conn,
            conn.execute(
                "SELECT artifact_root FROM workflow_artifact_roots WHERE workflow_id=? AND node_id=?",
                (workflow_id, node_id),
            ) as cur,
        ):
            row = await cur.fetchone()
        return row[0] if row else None

    async def patch(self, workflow_id: str, patch: ArtifactRootPatch) -> dict[str, Any]:
        normalized: dict[str, str | None] = {}
        for node_id, raw_path in patch.roots.items():
            if not node_id.strip() or node_id != node_id.strip():
                raise ValueError("node_id keys must be non-empty without surrounding whitespace")
            normalized[node_id] = (
                None if raw_path is None else validate_artifact_root_path(raw_path)
            )

        async def write(conn):
            current = await self._read(conn, workflow_id)
            if current["revision"] != patch.base_revision:
                raise ArtifactRootConflict(current)
            now = time.time()
            for node_id, path in normalized.items():
                if path is None:
                    await conn.execute(
                        "DELETE FROM workflow_artifact_roots WHERE workflow_id=? AND node_id=?",
                        (workflow_id, node_id),
                    )
                else:
                    await conn.execute(
                        "INSERT INTO workflow_artifact_roots VALUES (?,?,?,?) "
                        "ON CONFLICT(workflow_id, node_id) DO UPDATE SET "
                        "artifact_root=excluded.artifact_root, updated_ts=excluded.updated_ts",
                        (workflow_id, node_id, path, now),
                    )
            await conn.execute(
                "INSERT INTO workflow_artifact_root_revisions VALUES (?,?) "
                "ON CONFLICT(workflow_id) DO UPDATE SET revision=excluded.revision",
                (workflow_id, current["revision"] + 1),
            )
            return await self._read(conn, workflow_id)

        return await self.db.write(write)


async def resolve_job_workspace_root(
    db: Database, workflow_id: str, session: Any
) -> tuple[str | None, str | None]:
    """Return ``(effective_workspace_root, job_assign_override)`` for a dispatch.

    When no per-workflow override exists for ``(workflow_id, session.node_id)``,
    returns ``(session.workspace_root, None)`` so legacy nodes and default
    behaviour are completely untouched.
    """
    override = await ArtifactRootStore(db).get_for_node(workflow_id, session.node_id)
    if override is None:
        return session.workspace_root, None

    norm_override = validate_artifact_root_path(override)
    if not getattr(session, "job_workspace_root", False):
        raise ValueError(
            f"compute node {session.node_id!r} does not support per-workflow artifact "
            f"storage roots; upgrade the node or clear this workflow's storage override"
        )

    known_roots: list[str] = []
    if session.workspace_root:
        known_roots.append(posixpath.normpath(session.workspace_root))
    for root in session.legacy_workspace_roots or []:
        if root:
            known_roots.append(posixpath.normpath(root))

    if norm_override not in known_roots:
        raise ValueError(
            f"configured artifact storage root {norm_override!r} is not authorized on "
            f"compute node {session.node_id!r}; re-save the workflow storage setting "
            f"or register it in the node's workspace roots"
        )

    if session.workspace_root and norm_override == posixpath.normpath(session.workspace_root):
        return norm_override, None
    return norm_override, norm_override
