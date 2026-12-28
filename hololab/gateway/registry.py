"""Node registry — connected sessions + persistent node/pack rows."""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
import uuid
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite
from anyio import CapacityLimiter, to_thread
from fastapi import WebSocket

from hololab.package_identity import offered_identity, package_key, same_package
from hololab.persistence.db import Database
from hololab.protocol.messages import EnvironmentEvidenceEntry, GpuInfo, PackInventoryEntry
from hololab.type_registry import type_read_batch

if TYPE_CHECKING:
    from hololab.gateway.jobs import Job, JobState


class NodeAuthError(Exception):
    """Raised when a Register frame presents a known node_id with the wrong token.

    The socket handler converts this into a ``RegisterErr(code=auth_failed)``
    frame and closes the connection.
    """


def _latest_environment(*reports: dict[str, Any] | None) -> dict[str, Any] | None:
    # Equal timestamps retain the existing snapshot. Missing timestamps are
    # accepted for legacy inventories, but never displace timed evidence.
    def checked_at(report: dict[str, Any]) -> float:
        stamp = report.get("checked_at")
        return stamp if isinstance(stamp, (int, float)) else float("-inf")

    return max((report for report in reports if report is not None), key=checked_at, default=None)


def _matching_environment(
    pack: PackInventoryEntry, envs: dict[str, str], report: dict[str, Any] | None
) -> dict[str, Any] | None:
    runtime = pack.runtime or {}
    if (
        report is not None
        and report.get("environment_inventory_id") is not None
        and report["environment_inventory_id"] != pack.environment_inventory_id
    ):
        return None
    if (
        report is not None
        and "prefix" in report
        and runtime.get("mode") == "conda"
        and report["prefix"] != envs.get(runtime.get("env"))
    ):
        return None
    return report


@dataclass(frozen=True)
class CatalogSession:
    node_id: str
    packs: tuple[PackInventoryEntry, ...]
    envs: dict[str, str]
    pack_dirs: tuple[str, ...]


@dataclass
class NodeSession:
    """One active WebSocket session with a node.

    A ``NodeSession`` is process-local; it is not persisted. The persistent
    ``nodes`` row survives across sessions.

    ``workspace_root`` is the absolute path on the node under which its
    file server serves. The gateway uses it to compute preview proxy URLs
    (see :func:`hololab.gateway.app.handle_lookup`).
    """

    node_id: str
    session_id: str
    node_name: str
    ws: WebSocket
    advertised_url: str | None
    gpu: GpuInfo
    packs: list[PackInventoryEntry]
    protocol_v: int
    # The node's actual listener, used only as a compatibility fallback when
    # it did not send an advertised gateway-reachable origin.
    file_server_host: str | None = None
    file_server_port: int | None = None
    # Logical conda environment name -> absolute prefix, from this node's
    # config. Paths are meaningful only in this node's filesystem namespace.
    envs: dict[str, str] = field(default_factory=dict)
    workspace_root: str | None = None
    # Extra roots the node's file server ALSO serves (read-only for old
    # artifacts). The gateway tries stripping each of these when
    # computing preview proxy URLs so a handle produced under the old
    # root still resolves after the node has been relocated.
    legacy_workspace_roots: list[str] = field(default_factory=list)
    # Cobrowser integration — mirrored from the node's config.yaml via
    # the register frame (or refreshed by ``PATCH /api/nodes/{id}/config``
    # via node_config_set_req). The frontend reads it off
    # ``GET /api/nodes`` and hands it to ``window.flops.showDocument``
    # as ``deviceId`` for the "Open in Cocoder" button. Null when the
    # operator hasn't set it. See docs/cobrowser-integration.md.
    flops_executor_id: str | None = None
    # Primary packs directory. In the multi-pack-source world this is
    # ``pack_dirs[0]`` — kept as its own field for the "Jump to
    # source" manifest.yaml fallback (which resolves against a single
    # canonical root: the first one) and for backward-compat with
    # older frontends that read the scalar.
    packs_dir: str | None = None
    # Full list of pack source directories the node scans. Populated
    # by the modern Register frame; when a legacy node sends only
    # scalar ``packs_dir``, the registry wraps it in a single-entry
    # list at register time.
    install_destination: str | None = None
    pack_dirs: list[str] = field(default_factory=list)
    pack_sources: list[str] = field(default_factory=list)
    # Opt-in keeps older nodes from receiving an unknown envelope kind.
    intrinsics: list[str] = field(default_factory=list)
    library_wakeup: bool = False
    content_identity: bool = False
    case_data_identity: bool = False
    environment_checks: bool = False
    pending_environment: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    registry_v1: bool = False
    pack_install_v1: bool = False
    job_workspace_root: bool = False
    # ``token_issued`` is set when this session's register frame either
    # minted a fresh node_token or the gateway is (re-)issuing one. The
    # socket handler forwards it in RegisterOk so the node can persist it
    # to config.yaml. For steady-state reconnects it stays None.
    token_issued: str | None = None
    # Distinct, session-scoped credential for the reverse file tunnel.
    tunnel_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    connected_ts: float = field(default_factory=time.time)
    last_heartbeat_ts: float = field(default_factory=time.time)
    # Simple lock for send() so background tasks don't race on the socket.
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class NodeRegistry:
    """Tracks connected node sessions and persists node/pack metadata."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._sessions: dict[str, NodeSession] = {}  # node_id → session
        self._manifest_cache: dict[Path, tuple[tuple[int, ...], Any]] = {}
        self._manifest_cache_lock = threading.Lock()
        self._catalog_workers = CapacityLimiter(2)

    # -- session lifecycle ---------------------------------------------------

    async def register(
        self,
        *,
        ws: WebSocket,
        node_name: str,
        packs: list[PackInventoryEntry],
        envs: dict[str, str] | None = None,
        gpu: GpuInfo,
        advertised_url: str | None,
        protocol_v: int,
        node_id: str | None,
        file_server_host: str | None = None,
        file_server_port: int | None = None,
        node_token: str | None = None,
        workspace_root: str | None = None,
        legacy_workspace_roots: list[str] | None = None,
        flops_executor_id: str | None = None,
        packs_dir: str | None = None,
        pack_dirs: list[str] | None = None,
        install_destination: str | None = None,
        pack_sources: list[str] | None = None,
    ) -> NodeSession:
        """Register a node, applying the three-path identity rule:

        1. **Claim (id + matching token)** — the node presents both an id
           and a token that matches the stored one. Refresh session state
           on the existing row; ``token_issued`` on the session is None
           because nothing new needs to be sent back.

        2. **Reject (id + wrong token)** — someone is presenting a known
           id with the wrong secret. We raise :class:`NodeAuthError`; the
           caller renders a ``RegisterErr(code=auth_failed)`` and closes.
           The one benign exception is a legacy row with a NULL stored
           token: we treat that as "token not established yet" and mint
           one on this register (see path 3b).

        3. **Mint (no id, or id-not-in-DB, or legacy NULL-token row)** —
           mint a fresh ``node_token`` and, if the caller didn't bring an
           id, a fresh ``node_id`` too. The new token is placed on the
           session so the socket handler forwards it in RegisterOk for the
           node to persist.

        A fresh ``session_id`` is always issued regardless of path.

        Raises:
            NodeAuthError: on path 2 (id known, token wrong).
        """

        session_id = str(uuid.uuid4())
        now = time.time()
        gpu_json = gpu.model_dump_json()

        stored_token: str | None = None
        row_exists = False
        if node_id:
            async with (
                self._db.read() as conn,
                conn.execute("SELECT node_token FROM nodes WHERE node_id=?", (node_id,)) as cur,
            ):
                row = await cur.fetchone()
            if row is not None:
                row_exists = True
                stored_token = row[0]

        token_issued: str | None = None
        if not node_id or not row_exists:
            # Path 3a: fresh install (no id) OR id from a DB the gateway
            # has since lost (rare — e.g. gateway wiped its sqlite while
            # the node kept its config.yaml). Mint everything.
            node_id = node_id or str(uuid.uuid4())
            token_issued = secrets.token_urlsafe(32)
            effective_token = token_issued
        elif stored_token is None:
            # Path 3b: row exists but has no token yet — legacy pre-v4
            # registration or a token-less first register that predates
            # this scheme. Mint a token now and store it.
            token_issued = secrets.token_urlsafe(32)
            effective_token = token_issued
        elif node_token == stored_token:
            # Path 1: rightful owner reconnecting. No new secret to issue.
            effective_token = stored_token
        else:
            # Path 2: id known, presented token wrong (or missing). Do NOT
            # rotate the stored token — the real owner needs to keep using
            # theirs. The socket handler will reject this connection.
            raise NodeAuthError(
                f"node_id {node_id!r} exists but the presented node_token does not match"
            )

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO nodes (node_id, node_name, session_id, advertised_url, gpu_json,
                                   last_seen_ts, created_ts, online, node_token)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    node_name=excluded.node_name,
                    session_id=excluded.session_id,
                    advertised_url=excluded.advertised_url,
                    gpu_json=excluded.gpu_json,
                    last_seen_ts=excluded.last_seen_ts,
                    online=1,
                    node_token=COALESCE(nodes.node_token, excluded.node_token)
                """,
                (
                    node_id,
                    node_name,
                    session_id,
                    advertised_url,
                    gpu_json,
                    now,
                    now,
                    effective_token,
                ),
            )
            await conn.execute("DELETE FROM packs WHERE node_id=?", (node_id,))
            await conn.executemany(
                "INSERT INTO packs (node_id, name, version, manifest_hash) VALUES (?, ?, ?, ?)",
                [(node_id, pk.name, pk.version, pk.manifest_hash) for pk in packs],
            )

        await self._db.write(_write)

        session = NodeSession(
            node_id=node_id,
            session_id=session_id,
            node_name=node_name,
            ws=ws,
            advertised_url=advertised_url,
            gpu=gpu,
            packs=list(packs),
            envs=dict(envs or {}),
            protocol_v=protocol_v,
            file_server_host=file_server_host,
            file_server_port=file_server_port,
            workspace_root=workspace_root,
            legacy_workspace_roots=list(legacy_workspace_roots or []),
            flops_executor_id=flops_executor_id,
            packs_dir=packs_dir,
            install_destination=install_destination,
            # Multi-pack-source: prefer the modern list; fall back to
            # wrapping a legacy scalar so the wire remains consistent.
            pack_dirs=list(pack_dirs) if pack_dirs else ([packs_dir] if packs_dir else []),
            pack_sources=list(pack_sources or []),
            token_issued=token_issued,
        )
        # If there was an old session for this node_id, drop it silently — the
        # network layer will notice the old socket is dead soon.
        self._sessions[node_id] = session
        return session

    async def replace_packs(
        self,
        node_id: str,
        packs: list[PackInventoryEntry],
        envs: dict[str, str] | None = None,
        *,
        expected_session: NodeSession | None = None,
    ) -> None:
        """Replace the pack inventory for an already-connected node.

        Called when the node's on-disk packs change (add/remove/edit manifest)
        and it emits a ``packs_updated`` frame.
        """

        session = self._sessions.get(node_id)
        if session is None or (expected_session is not None and session is not expected_session):
            return
        new_envs = dict(envs or {})
        previous = {(pack.name, pack.version): pack for pack in session.packs}
        merged = []
        for pack in packs:
            key = (pack.name, pack.version)
            prior = previous.get(key)
            retained = None
            if (
                prior is not None
                and pack.manifest_hash == prior.manifest_hash
                and pack.code_sha256 == prior.code_sha256
                and pack.runtime == prior.runtime
                and pack.requires == prior.requires
                and session.envs == new_envs
                and pack.environment_inventory_id == prior.environment_inventory_id
            ):
                retained = prior.environment
            pending = None
            if pack.environment_inventory_id is not None:
                pending = session.pending_environment.pop(
                    (*key, pack.environment_inventory_id), None
                )
            environment = _latest_environment(
                *(
                    _matching_environment(pack, new_envs, report)
                    for report in (retained, pending, pack.environment)
                )
            )
            merged.append(pack.model_copy(update={"environment": environment}))
        session.packs = merged
        session.envs = new_envs

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute("DELETE FROM packs WHERE node_id=?", (node_id,))
            await conn.executemany(
                "INSERT INTO packs (node_id, name, version, manifest_hash) VALUES (?, ?, ?, ?)",
                [(node_id, pk.name, pk.version, pk.manifest_hash) for pk in packs],
            )

        await self._db.write(_write)

    async def replace_environment_evidence(
        self,
        node_id: str,
        evidence: list[EnvironmentEvidenceEntry],
        *,
        expected_session: NodeSession | None = None,
    ) -> bool:
        """Merge incremental node-local environment reports into inventory."""

        session = self._sessions.get(node_id)
        if session is None or (expected_session is not None and session is not expected_session):
            return False
        current = {
            (pack.name, pack.version, pack.environment_inventory_id): index
            for index, pack in enumerate(session.packs)
        }
        changed = False
        for item in evidence:
            # Older senders cannot bind a delta to a particular pack scan.
            # Their reports embedded in a full inventory still work.
            if item.environment_inventory_id is None:
                continue
            key = (item.name, item.version, item.environment_inventory_id)
            index = current.get(key)
            if index is None:
                pending = session.pending_environment
                if key not in pending and len(pending) >= 1024:
                    pending.pop(next(iter(pending)))
                pending[key] = _latest_environment(pending.get(key), item.report)
                continue
            pack = session.packs[index]
            report = _latest_environment(
                _matching_environment(pack, session.envs, pack.environment),
                _matching_environment(pack, session.envs, item.report),
            )
            if report != pack.environment:
                session.packs[index] = pack.model_copy(update={"environment": report})
                changed = True
        return changed

    async def mark_offline(
        self, node_id: str, *, expected_session: NodeSession | None = None
    ) -> None:
        """Persist node offline flag. Idempotent."""

        async def _write(conn: aiosqlite.Connection) -> None:
            if expected_session is not None and self._sessions.get(node_id) is not expected_session:
                return
            await conn.execute(
                "UPDATE nodes SET online=0 WHERE node_id=?",
                (node_id,),
            )

        await self._db.write(_write)
        if expected_session is None or self._sessions.get(node_id) is expected_session:
            self._sessions.pop(node_id, None)

    async def touch_heartbeat(self, node_id: str) -> None:
        """Update the in-memory last-heartbeat and persist ``last_seen_ts``."""

        session = self._sessions.get(node_id)
        if session is not None:
            session.last_heartbeat_ts = time.time()
        now = time.time()

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "UPDATE nodes SET last_seen_ts=? WHERE node_id=?",
                (now, node_id),
            )

        await self._db.write(_write)

    # -- lookups -------------------------------------------------------------

    def get_session(self, node_id: str) -> NodeSession | None:
        return self._sessions.get(node_id)

    def all_sessions(self) -> list[NodeSession]:
        return list(self._sessions.values())

    def find_session_for_pack(
        self, algorithm_name: str, algorithm_version: str
    ) -> NodeSession | None:
        """MVP scheduler: pick the first online node that has this pack.

        Real scheduling (affinity, load, GPU) lands later.
        """

        for session in self._sessions.values():
            for pk in session.packs:
                if same_package(pk.name, pk.version, algorithm_name, algorithm_version):
                    offered_identity(session.packs, algorithm_name, algorithm_version)
                    return session
        return None

    def _load_manifest_cached(self, path: Path) -> Any:
        """Reuse parsed YAML while the file is unchanged; never cache failures.

        Check metadata on every lookup so edits, replacements and deletions
        remain visible even before the node sends packs_updated. Catalogs
        themselves are rebuilt from live sessions, preserving availability.
        The parsed declaration is private. Copy mutable values at the point
        they enter a caller-visible port or catalog response.
        """
        from hololab.manifest import load_manifest

        stat = path.stat()
        stamp = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        with self._manifest_cache_lock:
            cached = self._manifest_cache.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        manifest, _sha = load_manifest(path)
        with self._manifest_cache_lock:
            if len(self._manifest_cache) >= 512 and path not in self._manifest_cache:
                self._manifest_cache.pop(next(iter(self._manifest_cache)))
            self._manifest_cache[path] = (stamp, manifest)
        return manifest

    def get_output_port_spec(
        self, algorithm_name: str, algorithm_version: str, output_port_name: str
    ) -> Any | None:
        """Return the raw manifest ``OutputSpec`` for one output port.

        Walks live sessions for a matching pack, loads its manifest.yaml,
        and returns the declared output port. Returns ``None`` when the
        pack isn't available on any live session (offline node, pack
        removed), or when the port isn't declared, or when the manifest
        file can't be loaded.

        Prefer this over the narrower :meth:`get_output_dim_labels` /
        upcoming preview lookups — one manifest load, N fields for the
        caller to read.
        """

        from pathlib import Path as _Path

        for session in self._sessions.values():
            for pk in session.packs:
                if not same_package(pk.name, pk.version, algorithm_name, algorithm_version):
                    continue
                try:
                    offered_identity(session.packs, algorithm_name, algorithm_version)
                except ValueError:
                    continue
                candidates: list[_Path] = []
                if pk.manifest_path:
                    candidates.append(_Path(pk.manifest_path))
                if pk.source_dir:
                    sd = _Path(pk.source_dir)
                    if sd.is_file():
                        candidates.append(sd)
                    else:
                        candidates.append(sd / "manifest.yaml")
                for root in session.pack_dirs:
                    candidates.append(_Path(root) / f"{pk.name}@{pk.version}" / "manifest.yaml")
                for p in candidates:
                    if not p.is_file():
                        continue
                    try:
                        manifest = self._load_manifest_cached(p)
                    except Exception:
                        continue
                    port = manifest.outputs.get(output_port_name)
                    return port.model_copy(deep=True) if port is not None else None
        return None

    def get_output_dim_labels(
        self, algorithm_name: str, algorithm_version: str, output_port_name: str
    ) -> list[str] | None:
        """Return the declared ``dim_labels`` for one output port.

        Thin wrapper around :meth:`get_output_port_spec` — kept as the
        stable name callers already use. See that method for lookup
        semantics.
        """
        port = self.get_output_port_spec(algorithm_name, algorithm_version, output_port_name)
        return list(port.dim_labels) if port is not None else None

    async def as_summary_json(self) -> list[dict[str, Any]]:
        """Cheap dump of currently-connected nodes for the frontend."""

        out: list[dict[str, Any]] = []
        for s in self._sessions.values():
            cache_key = (id(s.gpu), tuple(id(p) for p in s.packs))
            cached = getattr(s, "_summary_dump_cache", None)
            if cached is not None and cached[0] == cache_key:
                gpu_json, packs_json = cached[1], cached[2]
            else:
                gpu_json, packs_json = await asyncio.to_thread(
                    lambda s=s: (
                        s.gpu.model_dump(mode="json"),
                        [p.model_dump(mode="json") for p in s.packs],
                    )
                )
                s._summary_dump_cache = (cache_key, gpu_json, packs_json)
            out.append(
                {
                    "node_id": s.node_id,
                    "node_name": s.node_name,
                    "gpu": gpu_json,
                    "packs": packs_json,
                    "intrinsics": list(s.intrinsics),
                    "connected_ts": s.connected_ts,
                    "advertised_url": s.advertised_url,
                    "workspace_root": s.workspace_root,
                    "legacy_workspace_roots": list(s.legacy_workspace_roots),
                    "job_workspace_root": s.job_workspace_root,
                    "flops_executor_id": s.flops_executor_id,
                    "packs_dir": s.packs_dir,
                    "pack_dirs": list(s.pack_dirs),
                    "install_destination": s.install_destination,
                }
            )
        return out

    async def load_persisted_packs_json(self) -> list[dict[str, Any]]:
        """List all packs recorded in DB, even for offline nodes."""

        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT p.node_id, p.name, p.version, p.manifest_hash,
                       n.node_name, n.online
                FROM packs p
                LEFT JOIN nodes n USING(node_id)
                ORDER BY p.name, p.version
                """
            ) as cur,
        ):
            rows = await cur.fetchall()
        return [
            {
                "node_id": r[0],
                "name": r[1],
                "version": r[2],
                "manifest_hash": r[3],
                "node_name": r[4],
                "online": bool(r[5]),
            }
            for r in rows
        ]

    async def catalog_projection(
        self, *, keys: set[tuple[str, str]] | None = None
    ) -> list[dict[str, Any]]:
        """Build a palette response from one captured view of the online inventory."""
        sessions = tuple(
            CatalogSession(
                session.node_id, tuple(session.packs), dict(session.envs), tuple(session.pack_dirs)
            )
            for session in self._sessions.values()
        )
        return await to_thread.run_sync(
            partial(self.catalog_json, keys=keys, sessions=sessions), limiter=self._catalog_workers
        )

    @type_read_batch
    def catalog_json(
        self,
        *,
        keys: set[tuple[str, str]] | None = None,
        sessions: tuple[CatalogSession, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregated pack catalog with full port/param signatures.

        Deduped by (name, version) across all connected nodes so the frontend
        gets one entry per pack, plus the list of ``node_ids`` that currently
        offer it (for the assignment dropdown).

        This only sees packs from currently-connected sessions, which is
        exactly what the palette should show — you can't place a pack that
        no online node can execute.
        """

        from hololab.type_registry import registry as types

        types.refresh()

        if keys is not None:
            keys = {package_key(name, version) for name, version in keys}

        # (name, version) -> catalog entry
        by_key: dict[tuple[str, str], dict[str, Any]] = {}

        # We need the actual manifest for tags/params. Sessions carry only a
        # hash + name/version, so we walk each connected node's local packs
        # dir? No — the manifest lives on the node, not on the gateway. For
        # MVP, the palette relies on packs installed under the gateway host
        # too (dev/all-in-one). Multi-machine deployments will need a
        # ``manifest_yaml`` field pushed in ``packs_updated`` (deferred).
        # This is documented in docs/workflow-schema.md non-goals.

        # Practical workaround: walk pack roots on the gateway host to load
        # manifests by name+version. In the all-in-one deploy the gateway
        # and node share disk, so this works today.
        #
        # Preferred: use ``manifest_path`` from the pack inventory — the
        # node reported the exact resolved path (supports the polymorphic
        # pack_dirs contract). Fall back to guessing under source_dir /
        # session pack_dirs for pre-manifest_path nodes.
        from pathlib import Path as _Path

        def _try_load(
            name: str,
            version: str,
            manifest_path: str | None,
            source_dir: str | None,
            roots: list[str],
        ) -> Any:
            if manifest_path:
                p = _Path(manifest_path)
                if p.is_file():
                    m = self._load_manifest_cached(p)
                    return m
            candidates: list[_Path] = []
            if source_dir:
                sd = _Path(source_dir)
                # ``source_dir`` may itself point directly at a manifest
                # file in precise-file mode — check that first.
                if sd.is_file():
                    m = self._load_manifest_cached(sd)
                    return m
                candidates.append(sd)
            for r in roots:
                p = _Path(r)
                if p not in candidates:
                    candidates.append(p)
            for root in candidates:
                path = root / f"{name}@{version}" / "manifest.yaml"
                if path.is_file():
                    m = self._load_manifest_cached(path)
                    return m
            return None

        for session in sessions if sessions is not None else self._sessions.values():
            packs_by_key = {}
            for pk in session.packs:
                key = package_key(pk.name, pk.version)
                if keys is None or key in keys:
                    packs_by_key.setdefault(key, []).append(pk)

            for pk in session.packs:
                key = package_key(pk.name, pk.version)
                offered = packs_by_key.get(key)
                if offered is None:
                    continue
                conflict = None
                try:
                    offered_identity(offered, pk.name, pk.version)
                except ValueError as exc:
                    conflict = str(exc)
                content = getattr(pk, "content", None)
                if hasattr(content, "model_dump"):
                    content = content.model_dump(mode="json")
                entry = by_key.setdefault(
                    key,
                    {
                        "name": pk.name,
                        "version": pk.version,
                        "manifest_hash": pk.manifest_hash,
                        "type_generation": types.generation,
                        "code_sha256": getattr(pk, "code_sha256", None),
                        "content": content,
                        "root": getattr(pk, "root", "."),
                        "cold": getattr(pk, "cold", []),
                        "publication": getattr(pk, "publication", None),
                        "requires": getattr(pk, "requires", None),
                        "runtime": getattr(pk, "runtime", None),
                        "node_environments": {},
                        "locations_by_node": {},
                        # Kept per node: a catalog row is a package while
                        # environment evidence is package-by-node-by-time.
                        "environment_by_node": {},
                        "node_ids": [],
                        "inputs": {},
                        "outputs": {},
                        "param_groups": [],
                        "params": {},
                        "description": None,
                        "category": [],
                        "docs": None,
                        "source_entry": None,
                        "manifest_path": pk.manifest_path,
                        "source_dir": pk.source_dir,
                        "arrayable": False,
                        "parallelism": None,
                        "node_viewers": [],
                        "hide_default_output_previews": False,
                    },
                )
                if conflict:
                    # Keep a non-executable placeholder: dropping the catalog row would
                    # make the frontend drop an existing graph node on hydration.
                    if not entry["node_ids"]:
                        entry.update(
                            description=conflict,
                            manifest_hash="",
                            manifest_path=None,
                            source_dir=None,
                        )
                    continue
                if not entry["node_ids"]:
                    entry.update(
                        manifest_hash=pk.manifest_hash,
                        code_sha256=getattr(pk, "code_sha256", None),
                        content=content,
                        manifest_path=pk.manifest_path,
                        source_dir=pk.source_dir,
                        runtime=getattr(pk, "runtime", None),
                    )
                if session.node_id not in entry["node_ids"]:
                    entry["node_ids"].append(session.node_id)
                entry["locations_by_node"][session.node_id] = [
                    location.model_dump(mode="json") for location in pk.locations
                ]
                if pk.array_outputs:
                    entry.setdefault("array_outputs_by_node", {})[session.node_id] = {
                        port: binding.model_dump(mode="json")
                        for port, binding in pk.array_outputs.items()
                    }
                runtime = getattr(pk, "runtime", None)
                environment = getattr(pk, "environment", None)
                env_name = runtime.get("env") if isinstance(runtime, dict) else None
                entry["node_environments"][session.node_id] = {
                    "runtime": runtime,
                    # Derived mirror of the node's evidence prefix.  Do not
                    # independently resolve session.envs when modern evidence
                    # exists.  The fallback retains legacy-node support.
                    "path": environment.get("prefix")
                    if isinstance(environment, dict)
                    else (
                        session.envs.get(env_name)
                        if runtime and runtime.get("mode") != "host" and env_name
                        else None
                    ),
                }
                if environment is not None:
                    entry["environment_by_node"][session.node_id] = environment

                # Populate signature once, from the manifest on disk.
                if not entry["outputs"]:
                    manifest = _try_load(
                        pk.name,
                        pk.version,
                        pk.manifest_path,
                        pk.source_dir,
                        list(session.pack_dirs),
                    )
                    if manifest is not None:
                        entry["description"] = manifest.description
                        entry["category"] = list(manifest.category)
                        entry["docs"] = manifest.docs
                        entry["source_entry"] = manifest.source_entry
                        entry["root"] = manifest.root
                        entry["cold"] = list(manifest.cold)
                        entry["requires"] = (
                            manifest.requires.as_dict() if manifest.requires is not None else None
                        )
                        if pk.origin == "bundled" and manifest.array_operation is not None:
                            entry["array_operation"] = manifest.array_operation.model_dump(
                                mode="json"
                            )
                        entry["arrayable"] = manifest.arrayable
                        entry["parallelism"] = manifest.parallelism
                        entry["node_viewers"] = [
                            viewer.model_dump(mode="json") for viewer in manifest.node_viewers
                        ]
                        entry["hide_default_output_previews"] = (
                            manifest.hide_default_output_previews
                        )
                        entry["inputs"] = {
                            n: {
                                "tags": list(s.tags),
                                "required": s.required,
                                "inline": s.inline,
                                "inline_default": deepcopy(s.inline_default),
                                "require_axis_label_match": s.require_axis_label_match,
                                "storage": s.storage.value,
                                "description": s.description,
                                "arrayed": s.arrayed,
                                "scalar": s.scalar,
                                "dim_labels": list(s.dim_labels),
                                "content_dims_from": s.content_dims_from,
                                "any_of": [v.model_dump(mode="json") for v in s.any_of],
                            }
                            for n, s in manifest.inputs.items()
                        }
                        from hololab.gateway.tag_viewers import (
                            infer_preview_for_output,
                        )

                        entry["outputs"] = {
                            n: {
                                "tags": list(s.tags),
                                "storage": s.storage.value,
                                "description": s.description,
                                "arrayed": s.arrayed,
                                "scalar": s.scalar,
                                "tags_from": s.tags_from,
                                "dim_labels": list(s.dim_labels),
                                "dim_labels_from": s.dim_labels_from,
                                "dim_labels_from_input": s.dim_labels_from_input,
                                "dim_labels_drop_outer": s.dim_labels_drop_outer,
                                # Tag → viewer inference: if the manifest
                                # didn't declare an explicit ``preview:``
                                # block, look at the port's tags and
                                # pull the canonical viewer for that
                                # data class from the registry. Explicit
                                # declaration always wins.
                                "preview": (
                                    inferred.model_dump(mode="json")
                                    if (
                                        inferred := infer_preview_for_output(
                                            s.preview, list(s.tags), s.storage.value, s.arrayed
                                        )
                                    )
                                    is not None
                                    else None
                                ),
                            }
                            for n, s in manifest.outputs.items()
                        }
                        entry["param_groups"] = [
                            group.model_dump(mode="json") for group in manifest.param_groups
                        ]
                        entry["params"] = {
                            n: {
                                "type": s.type.value,
                                "items": s.items.value if s.items else None,
                                "min": s.min,
                                "max": s.max,
                                "values": deepcopy(s.values),
                                "pinned": s.pinned,
                                "group": s.group,
                                "default": deepcopy(s.default),
                                "description": s.description,
                                "optional": s.optional,
                                "must_exist": s.must_exist,
                                "path_kind": s.path_kind,
                            }
                            for n, s in manifest.params.items()
                        }

        return sorted(by_key.values(), key=lambda e: (e["name"], e["version"]))


# Rehydrate an offline flag on startup (in case gateway restarted uncleanly).
async def reset_all_online_flags(db: Database) -> None:
    """Set every node's ``online`` flag to 0. Called once at gateway startup."""

    async def _write(conn: aiosqlite.Connection) -> None:
        await conn.execute("UPDATE nodes SET online=0")

    await db.write(_write)


async def mark_stuck_jobs_orphaned(db: Database) -> int:
    """Mark ``assigned`` / ``running`` jobs as ``orphaned`` on gateway startup.

    Rationale: the gateway loses in-memory session state on restart,
    but the node's subprocess is a separate process and typically
    survives. Historically we marked every in-flight row ``interrupted``
    (terminal, no coming back) and lost work by the shovelful during
    dev-time gateway bounces. Now we mark them ``orphaned`` — a
    recoverable state — and rely on two reconciliation paths to finalise:

    * ``_handle_node_socket`` matches the node's live ``running_jobs``
      against our ``orphaned`` rows at register time and hoists still-
      alive ones back to ``running`` (and non-claimed ones to
      ``interrupted``, since if the node's daemon doesn't remember
      running them their terminal frames were lost).
    * A background sweeper finalises any ``orphaned`` row whose
      owning node hasn't reconnected within ``ORPHAN_GRACE_S`` seconds.

    ``pending`` rows are deliberately left alone: they weren't in-flight,
    they were just queued. The scheduler picks them up again on next
    tick; forcing them to ``interrupted`` used to make queue-during-crash
    dispatches vanish, which was another slice of the same problem.

    Returns the number of rows flipped. Called from ``_startup`` before
    the sweeper starts; safe to run on an already-clean DB.
    """

    reclaimable = ("assigned", "running")

    async def _write(conn: aiosqlite.Connection) -> int:
        placeholders = ",".join("?" for _ in reclaimable)
        cur = await conn.execute(
            f"UPDATE jobs SET state='orphaned', updated_ts=? WHERE state IN ({placeholders})",
            (time.time(), *reclaimable),
        )
        return cur.rowcount or 0

    return await db.write(_write)


async def mark_stuck_jobs_orphaned_for_node(db: Database, node_id: str) -> list[str]:
    """Mark this node's ``assigned`` / ``running`` jobs as ``orphaned``.

    Called from the WS-drop path in ``_handle_node_socket`` so a
    mid-flight disconnect stops leaving phantom in-flight rows behind.
    Startup uses the node-agnostic :func:`mark_stuck_jobs_orphaned`;
    mid-flight scopes to just the node whose socket died so a sibling
    node's live jobs stay untouched.

    Returns the job_ids that were flipped so the caller can broadcast
    ``job_update`` frames for each — the frontend needs to flip its dot
    from running-green to orphaned-blue immediately, not wait for the
    next poll.

    ``pending`` rows are left alone (same reasoning as the startup
    counterpart): they weren't in-flight, they were queued, and forcing
    them terminal here would strand shards the fanout pool never got a
    chance to dispatch.
    """

    reclaimable = ("assigned", "running")

    async def _write(conn: aiosqlite.Connection) -> list[str]:
        placeholders = ",".join("?" for _ in reclaimable)
        async with conn.execute(
            f"SELECT job_id FROM jobs WHERE node_id=? AND state IN ({placeholders})",
            (node_id, *reclaimable),
        ) as cur:
            ids = [row[0] for row in await cur.fetchall()]
        if not ids:
            return []
        now = time.time()
        id_placeholders = ",".join("?" for _ in ids)
        await conn.execute(
            f"UPDATE jobs SET state='orphaned', updated_ts=? WHERE job_id IN ({id_placeholders})",
            (now, *ids),
        )
        return ids

    return await db.write(_write)


async def finalize_stale_orphaned_jobs(
    db: Database,
    *,
    cutoff_ts: float,
    exclude_node_ids: set[str] | None = None,
) -> list[str]:
    """Sweep ``orphaned`` rows whose owner never came back to ``interrupted``.

    A grace-window sweeper — call this periodically from the gateway
    main loop. ``cutoff_ts`` is the age boundary: any ``orphaned`` row
    whose ``updated_ts`` is older than this gets flipped to
    ``interrupted``. ``exclude_node_ids`` names nodes that ARE currently
    connected (recently reconciled at register time); the sweeper
    skips their orphans so a slow reconcile doesn't race the sweeper.

    Returns the job_ids that were finalised so the caller can broadcast
    ``job_update`` frames for each — the frontend needs to flip its dot
    from orphaned-blue to interrupted-grey.
    """

    async def _write(conn: aiosqlite.Connection) -> list[str]:
        # First: collect the ids we're about to flip (SQLite doesn't
        # give us RETURNING in the version we support).
        where = "state='orphaned' AND updated_ts < ?"
        params: list[Any] = [cutoff_ts]
        if exclude_node_ids:
            placeholders = ",".join("?" for _ in exclude_node_ids)
            where += f" AND (node_id IS NULL OR node_id NOT IN ({placeholders}))"
            params.extend(exclude_node_ids)
        async with conn.execute(
            f"SELECT job_id FROM jobs WHERE {where}",
            params,
        ) as cur:
            ids = [row[0] for row in await cur.fetchall()]
        if not ids:
            return []
        now = time.time()
        placeholders = ",".join("?" for _ in ids)
        await conn.execute(
            (f"UPDATE jobs SET state='interrupted', updated_ts=? WHERE job_id IN ({placeholders})"),
            (now, *ids),
        )
        return ids

    return await db.write(_write)


# -- jobs store: thin CRUD over the ``jobs`` and ``job_events`` tables --------


class JobsStore:
    """CRUD for :class:`hololab.gateway.jobs.Job` rows + event append.

    Also exposes :meth:`wait_terminal`, an in-process event bus that lets
    callers (mainly the fan-out worker in ``execution._await_job_terminal``)
    subscribe to a job's terminal transition instead of polling. Any
    :meth:`update` call whose new state is terminal broadcasts to
    subscribers registered under that ``job_id``. Compared to a 500 ms
    poll floor, the event bus notifies waiters on the same tick as the
    DB commit — measured on a 100-shard fan-out (see the C2 benchmark
    write-up), this closes an aggregate ~6 s of tail latency across the
    dispatch pool without touching the state machine itself.
    """

    _TERMINAL_STATES: frozenset[str] = frozenset({"done", "failed", "cancelled", "interrupted"})

    def __init__(self, db: Database) -> None:
        self._db = db
        # Per-job list of Futures that will resolve to the terminal Job.
        # Populated by :meth:`wait_terminal`, drained by :meth:`update`
        # when a job flips into a terminal state.
        self._terminal_waiters: dict[str, list[asyncio.Future[Job]]] = {}

    async def set_code_identity(self, job_id: str, record: dict | None) -> None:
        if record is None:
            return
        encoded = json.dumps(record, sort_keys=True)

        async def write(conn):
            async with conn.execute(
                "SELECT record_json FROM job_code_identities WHERE job_id=?", (job_id,)
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                if row[0] != encoded:
                    raise ValueError(
                        "Recorded content identity cannot be replaced; submit a new run"
                    )
                return
            await conn.execute("INSERT INTO job_code_identities VALUES (?, ?)", (job_id, encoded))

        await self._db.write(write)

    async def get_code_identity(self, job_id: str) -> dict | None:
        async with (
            self._db.read() as conn,
            conn.execute(
                "SELECT record_json FROM job_code_identities WHERE job_id=?", (job_id,)
            ) as cur,
        ):
            row = await cur.fetchone()
        return json.loads(row[0]) if row else None

    async def create(self, job: Job) -> None:
        async def write(conn):
            await self._create_in_transaction(conn, job)

        await self._db.write(write)

    @staticmethod
    async def _create_in_transaction(conn, job: Job) -> None:
        from hololab.gateway.jobs import Job, JobState  # local import to avoid cycle

        assert isinstance(job, Job)

        # If the caller created a job that's already done and has both a
        # snapshot_id and a graph_node_id, we also write the V8
        # snapshot_jobs attribution row. Production creates go through
        # ``pending → done`` transitions and the WS handler writes the
        # attribution at DONE; direct-create-in-done-state (test seeds,
        # historical replay, rerun-from's synthetic bookkeeping) needs
        # us to do it here.
        also_attribute = (
            job.state is JobState.DONE
            and job.snapshot_id is not None
            and job.graph_node_id is not None
        )

        from hololab.gateway.artifact_lifecycle import (
            validate_input_references,
            validate_job_references,
            validate_snapshot_writable,
        )

        await validate_snapshot_writable(conn, job.snapshot_id)
        await validate_input_references(conn, job.input_handles.values())
        if job.reused_from_job_id or job.parent_job_id:
            await validate_job_references(conn, [job.reused_from_job_id or job.parent_job_id])
        await conn.execute(
            """
            INSERT INTO jobs
                (job_id, snapshot_id, workflow_id, node_id, graph_node_id,
                 algorithm_name, algorithm_version, params_json, input_handles_json,
                 state, progress_current, progress_total, fail_reason, fail_exit_code,
                 fail_message, created_ts, updated_ts, reused_from_job_id,
                 parent_job_id, shard_element_id, started_ts, expected_shards,
                 shard_element_ids_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id,
                job.snapshot_id,
                job.workflow_id,
                job.node_id,
                job.graph_node_id,
                job.algorithm_name,
                job.algorithm_version,
                json.dumps(job.params),
                json.dumps(job.input_handles),
                job.state.value,
                job.progress_current,
                job.progress_total,
                job.fail_reason.value if job.fail_reason else None,
                job.fail_exit_code,
                job.fail_message,
                job.created_ts,
                job.updated_ts,
                job.reused_from_job_id,
                job.parent_job_id,
                job.shard_element_id,
                job.started_ts,
                job.expected_shards,
                json.dumps(job.shard_element_ids) if job.shard_element_ids else None,
            ),
        )
        await conn.execute(
            "INSERT INTO job_events (job_id, kind, payload_json, ts) VALUES (?, ?, ?, ?)",
            (job.job_id, "created", json.dumps({"state": job.state.value}), job.created_ts),
        )
        if also_attribute:
            await conn.execute(
                """
                INSERT OR IGNORE INTO snapshot_jobs
                    (snapshot_id, job_id, graph_node_id)
                VALUES (?, ?, ?)
                """,
                (job.snapshot_id, job.job_id, job.graph_node_id),
            )

    async def create_many(self, jobs: list[Job]) -> None:
        """Insert N jobs + their ``created`` events under one SQLite transaction.

        Fan-out phase-1 (see :func:`hololab.gateway.execution._execute_fanout_body`)
        materializes every shard row upfront so the snapshot detail endpoint
        sees the full set from t=0. Serial :meth:`create` did that with N
        writer-loop round-trips + N commits + N fsyncs — for a 100-shard
        run that measured ~48 s of wall-clock, because every writer trip
        interleaves with unrelated gateway work on the event loop.

        This entry point coalesces those N transactions into one: the whole
        list lands in a single ``BEGIN … COMMIT`` cycle with one fsync at
        the tail. Semantics match :meth:`create` per-row (same SQL, same
        columns, same ``snapshot_jobs`` back-attribution for rows that are
        already DONE). An empty list is a no-op.
        """

        from hololab.gateway.jobs import Job, JobState  # local import to avoid cycle

        if not jobs:
            return
        for job in jobs:
            assert isinstance(job, Job)

        async def _write(conn: aiosqlite.Connection) -> None:
            from hololab.gateway.artifact_lifecycle import (
                validate_input_references,
                validate_job_references,
                validate_snapshot_writable,
            )

            for sid in {job.snapshot_id for job in jobs}:
                await validate_snapshot_writable(conn, sid)
            await validate_input_references(
                conn, [hid for job in jobs for hid in job.input_handles.values()]
            )
            await validate_job_references(
                conn,
                [
                    job.reused_from_job_id or job.parent_job_id
                    for job in jobs
                    if job.reused_from_job_id or job.parent_job_id
                ],
            )
            # Compose (val_tuple, event_tuple, snapshot_attr_tuple_or_None)
            # for every job so the loop body below stays flat.
            job_rows: list[tuple] = []
            event_rows: list[tuple] = []
            attr_rows: list[tuple] = []
            for job in jobs:
                job_rows.append(
                    (
                        job.job_id,
                        job.snapshot_id,
                        job.workflow_id,
                        job.node_id,
                        job.graph_node_id,
                        job.algorithm_name,
                        job.algorithm_version,
                        json.dumps(job.params),
                        json.dumps(job.input_handles),
                        job.state.value,
                        job.progress_current,
                        job.progress_total,
                        job.fail_reason.value if job.fail_reason else None,
                        job.fail_exit_code,
                        job.fail_message,
                        job.created_ts,
                        job.updated_ts,
                        job.reused_from_job_id,
                        job.parent_job_id,
                        job.shard_element_id,
                        job.started_ts,
                        job.expected_shards,
                        json.dumps(job.shard_element_ids) if job.shard_element_ids else None,
                    )
                )
                event_rows.append(
                    (
                        job.job_id,
                        "created",
                        json.dumps({"state": job.state.value}),
                        job.created_ts,
                    )
                )
                if (
                    job.state is JobState.DONE
                    and job.snapshot_id is not None
                    and job.graph_node_id is not None
                ):
                    attr_rows.append((job.snapshot_id, job.job_id, job.graph_node_id))

            await conn.executemany(
                """
                INSERT INTO jobs
                    (job_id, snapshot_id, workflow_id, node_id, graph_node_id,
                     algorithm_name, algorithm_version, params_json, input_handles_json,
                     state, progress_current, progress_total, fail_reason, fail_exit_code,
                     fail_message, created_ts, updated_ts, reused_from_job_id,
                     parent_job_id, shard_element_id, started_ts, expected_shards,
                     shard_element_ids_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                job_rows,
            )
            await conn.executemany(
                "INSERT INTO job_events (job_id, kind, payload_json, ts) VALUES (?, ?, ?, ?)",
                event_rows,
            )
            if attr_rows:
                await conn.executemany(
                    """
                    INSERT OR IGNORE INTO snapshot_jobs
                        (snapshot_id, job_id, graph_node_id)
                    VALUES (?, ?, ?)
                    """,
                    attr_rows,
                )

        await self._db.write(_write)

    async def update(self, job: Job, event_kind: str, event_payload_json: str) -> None:
        async def write(conn):
            await self._update_in_transaction(conn, job, event_kind, event_payload_json)

        await self._db.write(write)

        # After the commit lands, notify anyone awaiting this job's terminal
        # transition. Non-terminal updates (progress ticks, RUNNING flip)
        # are ignored — waiters only care about DONE / FAILED / CANCELLED
        # / INTERRUPTED. Notifying pre-commit would let a subscriber's
        # ``store.get(job_id)`` race the writer and see the pre-transition
        # row; running it post-commit guarantees the terminal state is
        # visible on the reader connection.
        if job.state.value in self._TERMINAL_STATES:
            self._notify_terminal(job)

    @staticmethod
    async def _update_in_transaction(
        conn, job: Job, event_kind: str, event_payload_json: str
    ) -> None:
        # V8 attribution: when a job transitions INTO done and has both
        # snapshot_id + graph_node_id, we also insert the snapshot_jobs
        # row here. The WS ``job_done`` handler also writes it (belt-and-
        # braces via INSERT OR IGNORE); this covers callers that bypass
        # the WS path (tests, adhoc jobs going through JobStateMachine
        # directly).
        from hololab.gateway.jobs import JobState  # local import to avoid cycle

        also_attribute = (
            job.state is JobState.DONE
            and job.snapshot_id is not None
            and job.graph_node_id is not None
        )

        if also_attribute:
            from hololab.gateway.artifact_lifecycle import (
                validate_job_references,
                validate_snapshot_writable,
            )

            await validate_snapshot_writable(conn, job.snapshot_id)
            await validate_job_references(conn, [job.job_id])
        await conn.execute(
            """
            UPDATE jobs SET
                node_id=?,
                state=?,
                progress_current=?,
                progress_total=?,
                fail_reason=?,
                fail_exit_code=?,
                fail_message=?,
                updated_ts=?,
                started_ts=COALESCE(started_ts, ?)
            WHERE job_id=?
            """,
            (
                job.node_id,
                job.state.value,
                job.progress_current,
                job.progress_total,
                job.fail_reason.value if job.fail_reason else None,
                job.fail_exit_code,
                job.fail_message,
                job.updated_ts,
                job.started_ts,
                job.job_id,
            ),
        )
        await conn.execute(
            "INSERT INTO job_events (job_id, kind, payload_json, ts) VALUES (?, ?, ?, ?)",
            (job.job_id, event_kind, event_payload_json, job.updated_ts),
        )
        if also_attribute:
            await conn.execute(
                """
                INSERT OR IGNORE INTO snapshot_jobs
                    (snapshot_id, job_id, graph_node_id)
                VALUES (?, ?, ?)
                """,
                (job.snapshot_id, job.job_id, job.graph_node_id),
            )

    async def create_assigned(
        self, job: Job, *, node_id: str, code_identity: dict | None, attribute: bool
    ) -> Job:
        """Commit creation, immutable evidence and assignment before the node can see it."""
        from hololab.gateway.jobs import JobState, JobStateMachine, event_from_transition

        async def write(conn):
            await self._create_in_transaction(conn, job)
            if code_identity is not None:
                await conn.execute(
                    "INSERT INTO job_code_identities VALUES (?, ?)",
                    (job.job_id, json.dumps(code_identity, sort_keys=True)),
                )
            if attribute:
                await SnapshotJobsStore.attribute_in_transaction(
                    conn, job.snapshot_id, [(job.job_id, job.graph_node_id)]
                )
            assigned = JobStateMachine.transition(job, JobState.ASSIGNED, node_id=node_id)
            kind, payload = event_from_transition(job, assigned)
            await self._update_in_transaction(conn, assigned, kind, payload)
            return assigned

        return await self._db.write(write)

    async def record_event(
        self, job_id: str, kind: str, payload: dict[str, Any] | None = None
    ) -> None:
        """Persist a lifecycle observation without changing the job state.

        Gateway send and node receipt are not state transitions. Keeping them
        durable lets operators separate transport/setup/fork latency without
        abusing ``updated_ts`` or inventing a cosmetic state.
        """

        now = time.time()

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "INSERT INTO job_events (job_id, kind, payload_json, ts) VALUES (?, ?, ?, ?)",
                (job_id, kind, json.dumps(payload or {}), now),
            )

        await self._db.write(_write)

    def _notify_terminal(self, job: Job) -> None:
        """Fulfill every pending future waiting on ``job.job_id``. Idempotent
        — a re-transition to the same terminal state (shouldn't happen per
        the state machine but doesn't hurt) is a no-op because the futures
        list is popped on first notify.
        """

        waiters = self._terminal_waiters.pop(job.job_id, None)
        if not waiters:
            return
        for fut in waiters:
            if not fut.done():
                fut.set_result(job)

    async def wait_terminal(self, job_id: str, *, timeout_s: float) -> Job:
        """Block until ``job_id`` reaches a terminal state, or raise on timeout.

        Event-bus replacement for the old poll loop (previously
        ``asyncio.sleep(0.5)`` between ``store.get`` reads — see
        ``execution._await_job_terminal``). The registered future is
        fulfilled by :meth:`update` from the same event loop that runs
        the DB writer, so there's no cross-thread signalling to worry
        about.

        Race handling: we register the waiter BEFORE doing the first
        ``store.get``. If the job is already terminal by the time we
        look, we still see it (either the current DB row is terminal,
        or a concurrent ``update`` on the writer thread has already
        set our future). Both cases return immediately.
        """

        import contextlib

        from hololab.gateway.jobs import JobState  # local import to avoid cycle

        loop = asyncio.get_event_loop()
        fut: asyncio.Future[Job] = loop.create_future()
        self._terminal_waiters.setdefault(job_id, []).append(fut)
        _terminal = {
            JobState.DONE,
            JobState.FAILED,
            JobState.CANCELLED,
            JobState.INTERRUPTED,
        }
        try:
            # First read after subscribing — closes the race where the
            # job flipped to terminal between the caller's decision to
            # wait and our register above.
            current = await self.get(job_id)
            if current is not None and current.state in _terminal and not fut.done():
                fut.set_result(current)

            return await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            # Whether we returned via event, timeout, or exception, take
            # our future out of the waiter list so it doesn't leak into
            # a later terminal notification for a recycled job_id (UUID
            # collisions don't happen in practice, but this is cheap
            # bookkeeping and it keeps the map bounded).
            pending = self._terminal_waiters.get(job_id)
            if pending is not None:
                with contextlib.suppress(ValueError):
                    pending.remove(fut)
                if not pending:
                    self._terminal_waiters.pop(job_id, None)

    async def get(self, job_id: str) -> Job | None:
        from hololab.gateway.jobs import Job, JobState
        from hololab.protocol.messages import JobFailReason

        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT job_id, snapshot_id, workflow_id, node_id, graph_node_id,
                       algorithm_name, algorithm_version, params_json, input_handles_json,
                       state, progress_current, progress_total, fail_reason, fail_exit_code,
                       fail_message, created_ts, updated_ts, reused_from_job_id,
                       parent_job_id, shard_element_id, started_ts, expected_shards,
                       shard_element_ids_json
                FROM jobs WHERE job_id=?
                """,
                (job_id,),
            ) as cur,
        ):
            row = await cur.fetchone()

        if row is None:
            return None
        return Job(
            job_id=row[0],
            snapshot_id=row[1],
            workflow_id=row[2],
            node_id=row[3],
            graph_node_id=row[4],
            algorithm_name=row[5],
            algorithm_version=row[6],
            params=json.loads(row[7]),
            input_handles=json.loads(row[8]),
            state=JobState(row[9]),
            progress_current=row[10],
            progress_total=row[11],
            fail_reason=JobFailReason(row[12]) if row[12] else None,
            fail_exit_code=row[13],
            fail_message=row[14],
            created_ts=row[15],
            updated_ts=row[16],
            reused_from_job_id=row[17],
            parent_job_id=row[18],
            shard_element_id=row[19],
            started_ts=row[20],
            expected_shards=row[21],
            shard_element_ids=json.loads(row[22]) if row[22] else None,
        )

    async def list_shards_of(self, parent_job_id: str) -> list[Job]:
        """Return every shard job attributed to the given parent, oldest first.

        Used by the fan-in step of arrayed<T> fan-out to collect all shard
        outputs before registering the aggregate parent handle. Ordered by
        ``created_ts`` so the shard list mirrors the sequential dispatch
        order the scheduler produced.
        """

        from hololab.gateway.jobs import Job, JobState
        from hololab.protocol.messages import JobFailReason

        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT job_id, snapshot_id, workflow_id, node_id, graph_node_id,
                       algorithm_name, algorithm_version, params_json, input_handles_json,
                       state, progress_current, progress_total, fail_reason, fail_exit_code,
                       fail_message, created_ts, updated_ts, reused_from_job_id,
                       parent_job_id, shard_element_id, started_ts, expected_shards,
                       shard_element_ids_json
                FROM jobs
                WHERE parent_job_id=?
                ORDER BY created_ts ASC
                """,
                (parent_job_id,),
            ) as cur,
        ):
            rows = await cur.fetchall()

        return [
            Job(
                job_id=r[0],
                snapshot_id=r[1],
                workflow_id=r[2],
                node_id=r[3],
                graph_node_id=r[4],
                algorithm_name=r[5],
                algorithm_version=r[6],
                params=json.loads(r[7]),
                input_handles=json.loads(r[8]),
                state=JobState(r[9]),
                progress_current=r[10],
                progress_total=r[11],
                fail_reason=JobFailReason(r[12]) if r[12] else None,
                fail_exit_code=r[13],
                fail_message=r[14],
                created_ts=r[15],
                updated_ts=r[16],
                reused_from_job_id=r[17],
                parent_job_id=r[18],
                shard_element_id=r[19],
                started_ts=r[20],
                expected_shards=r[21],
                shard_element_ids=json.loads(r[22]) if r[22] else None,
            )
            for r in rows
        ]

    async def terminalize_pending_children_of_terminal_parents(
        self,
        parent_job_ids: list[str] | None = None,
    ) -> list[Job]:
        """Close never-dispatched fan-out shards whose coordinator is terminal.

        Fan-out creates every shard row up front, while its in-memory pool
        advances only ``parallelism`` rows at a time.  If that pool disappears
        (for example a gateway restart) after its parent is terminalised, the
        remaining PENDING rows have no scheduler left that can ever assign
        them.  Keeping those rows live is both misleading and, worse, makes a
        later run look as though work is still queued.

        This is deliberately limited to PENDING children.  ASSIGNED/RUNNING
        shards may already have reached a node and must follow the existing
        orphan/reconcile path; touching them here could kill real work.
        CANCELLED parents yield CANCELLED children.  Every other terminal
        parent yields INTERRUPTED children: no subprocess ran, so copying
        DONE/FAILED onto the child would be a lie.  The conditional UPDATE
        makes repeated recovery sweeps idempotent and closes the race with a
        shard that is being assigned at the same time.

        When ``parent_job_ids`` is ``None`` this is the startup repair sweep
        for already-terminal historical parents.  Callers should broadcast
        the returned rows after the transaction commits.
        """

        terminal_states = ("done", "failed", "cancelled", "interrupted")

        async def _write(conn: aiosqlite.Connection) -> list[str]:
            where = "c.state='pending' AND p.parent_job_id IS NULL AND p.state IN (?, ?, ?, ?)"
            params: list[Any] = list(terminal_states)
            if parent_job_ids is not None:
                if not parent_job_ids:
                    return []
                placeholders = ",".join("?" for _ in parent_job_ids)
                where += f" AND p.job_id IN ({placeholders})"
                params.extend(parent_job_ids)

            async with conn.execute(
                f"""
                SELECT c.job_id, c.parent_job_id, p.state
                FROM jobs c
                JOIN jobs p ON p.job_id=c.parent_job_id
                WHERE {where}
                """,
                params,
            ) as cur:
                candidates = await cur.fetchall()

            now = time.time()
            changed: list[str] = []
            for child_id, parent_id, parent_state in candidates:
                child_state = "cancelled" if parent_state == "cancelled" else "interrupted"
                fail_reason = "cancelled" if child_state == "cancelled" else "system_error"
                message = (
                    "fan-out coordinator was cancelled before this shard was dispatched"
                    if child_state == "cancelled"
                    else "fan-out coordinator became terminal before this shard was dispatched"
                )
                cur = await conn.execute(
                    """
                    UPDATE jobs
                    SET state=?, fail_reason=?, fail_message=?, updated_ts=?
                    WHERE job_id=? AND state='pending'
                    """,
                    (child_state, fail_reason, message, now, child_id),
                )
                if not cur.rowcount:
                    continue
                await conn.execute(
                    "INSERT INTO job_events (job_id, kind, payload_json, ts) VALUES (?, ?, ?, ?)",
                    (
                        child_id,
                        f"transition:{child_state}",
                        json.dumps(
                            {
                                "from": "pending",
                                "to": child_state,
                                "cause": "terminal_parent",
                                "parent_job_id": parent_id,
                                "parent_state": parent_state,
                            },
                            sort_keys=True,
                        ),
                        now,
                    ),
                )
                changed.append(child_id)
            return changed

        changed_ids = await self._db.write(_write)
        changed: list[Job] = []
        for child_id in changed_ids:
            child = await self.get(child_id)
            if child is None:  # pragma: no cover - concurrent deletion guard
                continue
            changed.append(child)
            self._notify_terminal(child)
        return changed

    async def list_orphaned_for_node(self, node_id: str) -> list[Job]:
        """Return every ``orphaned`` job owned by the given node.

        Used at register-time reconciliation to match the node's live
        ``running_jobs`` claim against DB rows that were flipped to
        ``orphaned`` at gateway startup. Result order matches
        ``created_ts`` ASC so the caller processes shards in dispatch
        order — useful for logs but not semantically required.
        """

        from hololab.gateway.jobs import Job, JobState
        from hololab.protocol.messages import JobFailReason

        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT job_id, snapshot_id, workflow_id, node_id, graph_node_id,
                       algorithm_name, algorithm_version, params_json, input_handles_json,
                       state, progress_current, progress_total, fail_reason, fail_exit_code,
                       fail_message, created_ts, updated_ts, reused_from_job_id,
                       parent_job_id, shard_element_id, started_ts, expected_shards,
                       shard_element_ids_json
                FROM jobs
                WHERE state='orphaned' AND node_id=?
                ORDER BY created_ts ASC
                """,
                (node_id,),
            ) as cur,
        ):
            rows = await cur.fetchall()

        return [
            Job(
                job_id=r[0],
                snapshot_id=r[1],
                workflow_id=r[2],
                node_id=r[3],
                graph_node_id=r[4],
                algorithm_name=r[5],
                algorithm_version=r[6],
                params=json.loads(r[7]),
                input_handles=json.loads(r[8]),
                state=JobState(r[9]),
                progress_current=r[10],
                progress_total=r[11],
                fail_reason=JobFailReason(r[12]) if r[12] else None,
                fail_exit_code=r[13],
                fail_message=r[14],
                created_ts=r[15],
                updated_ts=r[16],
                reused_from_job_id=r[17],
                parent_job_id=r[18],
                shard_element_id=r[19],
                started_ts=r[20],
                expected_shards=r[21],
                shard_element_ids=json.loads(r[22]) if r[22] else None,
            )
            for r in rows
        ]

    async def list_recent(
        self,
        limit: int = 100,
        *,
        workflow_id: str | None = None,
        state: str | None = None,
        algorithm_name: str | None = None,
        order: str = "desc",
        include_cases: bool = True,
        case_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent jobs as JSON-friendly dicts.

        Filters (all optional) are AND-composed. ``order`` is "desc"
        (newest first, default — matches the panel + Gallery) or "asc"
        (oldest first, useful for agents walking a workflow's history).

        ``case_id`` scopes to jobs credibly attributed to that Case within
        their workflow: originating snapshot ``snapshots.case_id``, fan-out
        parent's originating snapshot, or surviving ``snapshot_jobs``
        membership on the job or its fan-out parent (covering shared/inherited
        jobs and fan-out shards even if an earlier origin snapshot was deleted).
        Never matches legacy runs (``case_id IS NULL``) or unmaterialized
        attempts without a snapshot.

        ``state`` accepts an exact state string (``pending`` / ``running``
        / ``done`` / etc.) OR the alias ``"live"``, which expands to the
        union ``(pending, assigned, running, orphaned)`` — the same set
        the cancel-all endpoint targets.
        """

        resolved_case_expr = """
            CASE
                WHEN os.snapshot_id IS NOT NULL THEN os.case_id
                WHEN ps.snapshot_id IS NOT NULL THEN ps.case_id
                ELSE (
                    SELECT CASE
                        WHEN COUNT(DISTINCT s2.case_id) = 1 THEN MIN(s2.case_id)
                        ELSE NULL
                    END
                    FROM snapshot_jobs sj2
                    JOIN snapshots s2 ON s2.snapshot_id = sj2.snapshot_id
                    WHERE sj2.job_id IN (j.job_id, COALESCE(j.parent_job_id, j.job_id))
                      AND s2.workflow_id = j.workflow_id
                      AND s2.case_id IS NOT NULL
                )
            END
        """

        clauses: list[str] = []
        params: list[Any] = []
        if case_id is not None:
            clauses.append(
                """
                (
                    (os.snapshot_id IS NOT NULL AND os.case_id = ?)
                    OR (j.parent_job_id IS NOT NULL AND ps.snapshot_id IS NOT NULL AND ps.case_id = ?)
                    OR EXISTS (
                        SELECT 1
                        FROM snapshot_jobs sj
                        JOIN snapshots s ON s.snapshot_id = sj.snapshot_id
                        WHERE sj.job_id IN (j.job_id, COALESCE(j.parent_job_id, j.job_id))
                          AND s.workflow_id = j.workflow_id
                          AND s.case_id = ?
                    )
                )
                """
            )
            params.extend((case_id, case_id, case_id))
        elif not include_cases:
            clauses.append(f"({resolved_case_expr}) IS NULL")
        if workflow_id:
            clauses.append("j.workflow_id=?")
            params.append(workflow_id)
        if state == "live":
            clauses.append("j.state IN ('pending', 'assigned', 'running', 'orphaned')")
        elif state:
            clauses.append("j.state=?")
            params.append(state)
        if algorithm_name:
            clauses.append("j.algorithm_name=?")
            params.append(algorithm_name)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        direction = "ASC" if order.lower() == "asc" else "DESC"

        async with (
            self._db.read() as conn,
            conn.execute(
                f"""
                SELECT j.job_id, j.workflow_id, j.node_id, j.graph_node_id, j.algorithm_name,
                       j.algorithm_version, j.state, j.progress_current, j.progress_total,
                       j.fail_reason, j.created_ts, j.updated_ts, j.started_ts,
                       j.parent_job_id, j.shard_element_id, j.expected_shards,
                       j.shard_element_ids_json, j.snapshot_id,
                       {resolved_case_expr} AS case_id
                FROM jobs j
                LEFT JOIN snapshots os
                  ON os.snapshot_id = j.snapshot_id AND os.workflow_id = j.workflow_id
                LEFT JOIN jobs p
                  ON p.job_id = j.parent_job_id AND p.workflow_id = j.workflow_id
                LEFT JOIN snapshots ps
                  ON ps.snapshot_id = p.snapshot_id AND ps.workflow_id = j.workflow_id
                {where}
                ORDER BY j.created_ts {direction}, j.job_id {direction}
                LIMIT ?
                """,
                (*params, limit),
            ) as cur,
        ):
            rows = await cur.fetchall()

        return [
            {
                "job_id": r[0],
                "workflow_id": r[1],
                "node_id": r[2],
                "graph_node_id": r[3],
                "algorithm_name": r[4],
                "algorithm_version": r[5],
                "state": r[6],
                "progress": {"current": r[7], "total": r[8]} if r[7] is not None else None,
                "fail_reason": r[9],
                "created_ts": r[10],
                "updated_ts": r[11],
                "started_ts": r[12],
                "parent_job_id": r[13],
                "shard_element_id": r[14],
                "expected_shards": r[15],
                "shard_element_ids": json.loads(r[16]) if r[16] else None,
                "snapshot_id": r[17],
                "case_id": r[18],
            }
            for r in rows
        ]

    async def resolve_case_id(self, job_id: str) -> str | None:
        """Resolve authoritative Case attribution for one job (None for legacy/unscoped)."""

        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT CASE
                    WHEN os.snapshot_id IS NOT NULL THEN os.case_id
                    WHEN ps.snapshot_id IS NOT NULL THEN ps.case_id
                    ELSE (
                        SELECT CASE
                            WHEN COUNT(DISTINCT s2.case_id) = 1 THEN MIN(s2.case_id)
                            ELSE NULL
                        END
                        FROM snapshot_jobs sj2
                        JOIN snapshots s2 ON s2.snapshot_id = sj2.snapshot_id
                        WHERE sj2.job_id IN (j.job_id, COALESCE(j.parent_job_id, j.job_id))
                          AND s2.workflow_id = j.workflow_id
                          AND s2.case_id IS NOT NULL
                    )
                END
                FROM jobs j
                LEFT JOIN snapshots os
                  ON os.snapshot_id = j.snapshot_id AND os.workflow_id = j.workflow_id
                LEFT JOIN jobs p
                  ON p.job_id = j.parent_job_id AND p.workflow_id = j.workflow_id
                LEFT JOIN snapshots ps
                  ON ps.snapshot_id = p.snapshot_id AND ps.workflow_id = j.workflow_id
                WHERE j.job_id = ?
                """,
                (job_id,),
            ) as cur,
        ):
            row = await cur.fetchone()
        return row[0] if row else None

    async def list_by_snapshot(self, snapshot_id: str) -> list[dict[str, Any]]:
        """Every job belonging to one snapshot (i.e. one "run").

        Two selection sources are UNIONed:

        1. ``snapshot_jobs`` — the V8 lineage-first bridge that records
           which produced job satisfies each ``graph_node_id`` in this
           snapshot. Under the Continue/Fork model a job (including one
           first produced for an earlier snapshot) can attribute to any
           number of snapshots that share its output; a Fork that
           reuses upstream artifacts sees the original producing jobs
           verbatim (real state, real timestamps) — not the
           ``reused_from_job_id`` bookkeeping shells the pre-V8
           rerun-from path used to synthesise.

        2. ``jobs.snapshot_id`` filtered to non-done — the failed /
           cancelled / interrupted attempts made *against* this
           snapshot. These are not attributions (they produced no
           artifact) but they still belong in the run view so the user
           can see which steps failed.

        Duplicate rows (job_id present in both sources) are keyed on
        ``job_id`` and de-duplicated, preferring the bridge row for its
        ``graph_node_id`` value.

        Returned in job creation order.
        """

        return (await self.list_by_snapshots([snapshot_id]))[snapshot_id]

    async def protected_graph_nodes(self, snapshot_id: str) -> set[str]:
        """Read only membership identities needed by the Continue decision."""
        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT graph_node_id FROM snapshot_jobs WHERE snapshot_id=?
                UNION
                SELECT j.graph_node_id FROM jobs j
                WHERE j.snapshot_id=? AND j.state!='done'
                  AND NOT EXISTS (
                      SELECT 1 FROM snapshot_jobs sj
                      WHERE sj.snapshot_id=j.snapshot_id AND sj.job_id=j.job_id
                  )
                """,
                (snapshot_id, snapshot_id),
            ) as cur,
        ):
            return {row[0] for row in await cur.fetchall() if row[0]}

    async def list_by_snapshots(
        self,
        snapshot_ids: list[str],
        *,
        connection: aiosqlite.Connection | None = None,
        members_only: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """Hydrate candidate memberships and shared handles in one read transaction."""
        by_snapshot = {sid: [] for sid in snapshot_ids}
        if not by_snapshot:
            return by_snapshot

        encoded_ids = json.dumps(list(by_snapshot))
        # Forks require actual snapshot membership. Canvas readers also
        # display legacy unfinished attempts that never acquired a bridge row.
        unattributed = (
            ""
            if members_only
            else """
                UNION ALL
                SELECT j.job_id, j.workflow_id, j.node_id, j.graph_node_id,
                       j.algorithm_name, j.algorithm_version,
                       j.state, j.progress_current, j.progress_total,
                       j.fail_reason, j.fail_exit_code, j.fail_message,
                       j.params_json, j.input_handles_json,
                       j.created_ts, j.updated_ts,
                       j.reused_from_job_id, j.started_ts,
                       j.parent_job_id, j.shard_element_id, j.expected_shards,
                       j.shard_element_ids_json, j.snapshot_id
                FROM jobs j
                WHERE j.snapshot_id IN (SELECT value FROM json_each(?))
                  AND j.state != 'done'
                  AND NOT EXISTS (
                      SELECT 1 FROM snapshot_jobs sj2
                      WHERE sj2.snapshot_id = j.snapshot_id AND sj2.job_id = j.job_id
                  )
        """
        )
        arguments = (encoded_ids,) if members_only else (encoded_ids, encoded_ids)
        async with self._db.read() if connection is None else nullcontext(connection) as conn:
            async with conn.execute(
                f"""
                SELECT j.job_id, j.workflow_id, j.node_id, sj.graph_node_id,
                       j.algorithm_name, j.algorithm_version,
                       j.state, j.progress_current, j.progress_total,
                       j.fail_reason, j.fail_exit_code, j.fail_message,
                       j.params_json, j.input_handles_json,
                       j.created_ts, j.updated_ts,
                       j.reused_from_job_id, j.started_ts,
                       j.parent_job_id, j.shard_element_id, j.expected_shards,
                       j.shard_element_ids_json, sj.snapshot_id AS membership_snapshot
                FROM snapshot_jobs sj
                JOIN jobs j ON j.job_id = sj.job_id
                WHERE sj.snapshot_id IN (SELECT value FROM json_each(?))
                {unattributed}
                ORDER BY membership_snapshot, created_ts ASC
                """,
                arguments,
            ) as cur:
                rows = await cur.fetchall()

            # Bridge membership wins, including when one job is attributed
            # under different graph node IDs in different snapshots.
            unique_rows = {}
            for row in rows:
                unique_rows.setdefault((row[22], row[0]), row)
            rows = list(unique_rows.values())

            # For output-handle lookup: handles are keyed by the
            # *producing* job_id. Under the new bridge, snapshot_jobs
            # attributes the origin job directly, so a simple lookup by
            # each row's own job_id is correct — no reused_from_job_id
            # walk required. We keep the reused_from_job_id fallback
            # for defence in depth: any pre-V8 row that slipped through
            # backfill still resolves.
            lookup_ids = list(
                dict.fromkeys(jid for row in rows for jid in (row[0], row[16]) if jid)
            )
            output_handles_by_id: dict[str, dict[str, str]] = {jid: {} for jid in lookup_ids}
            output_handle_states_by_id: dict[str, dict[str, str]] = {jid: {} for jid in lookup_ids}
            if lookup_ids:
                async with conn.execute(
                    """
                    SELECT job_id, output_port_name, handle_id, deleted_ts
                    FROM handles
                    WHERE job_id IN (SELECT value FROM json_each(?))
                      AND output_port_name IS NOT NULL
                    """,
                    (json.dumps(lookup_ids),),
                ) as cur:
                    for h_job_id, port_name, handle_id, deleted_ts in await cur.fetchall():
                        output_handles_by_id[h_job_id][port_name] = handle_id
                        output_handle_states_by_id[h_job_id][port_name] = (
                            "deleted" if deleted_ts is not None else "pending"
                        )

        for r in rows:
            by_snapshot[r[22]].append(
                {
                    "job_id": r[0],
                    "workflow_id": r[1],
                    "node_id": r[2],
                    "graph_node_id": r[3],
                    "algorithm_name": r[4],
                    "algorithm_version": r[5],
                    "state": r[6],
                    "progress": {"current": r[7], "total": r[8]} if r[7] is not None else None,
                    "fail_reason": r[9],
                    "fail_exit_code": r[10],
                    "fail_message": r[11],
                    "params": json.loads(r[12]),
                    "input_handles": json.loads(r[13]),
                    "output_handles": (
                        output_handles_by_id.get(r[0])
                        or (output_handles_by_id.get(r[16]) if r[16] is not None else None)
                        or None
                    ),
                    "output_handle_states": (
                        output_handle_states_by_id.get(r[0])
                        or (output_handle_states_by_id.get(r[16]) if r[16] is not None else None)
                        or {}
                    ),
                    "reused_from_job_id": r[16],
                    "started_ts": r[17],
                    "parent_job_id": r[18],
                    "shard_element_id": r[19],
                    "expected_shards": r[20],
                    "shard_element_ids": json.loads(r[21]) if r[21] else None,
                    "created_ts": r[14],
                    "updated_ts": r[15],
                }
            )
        return by_snapshot


# -- snapshot_jobs bridge: many-to-many attribution ---------------------------


_ATTRIBUTED_JOB = """
WITH candidates AS (
    SELECT j.job_id, j.parent_job_id, j.created_ts
    FROM snapshot_jobs sj
    JOIN jobs j ON j.job_id = sj.job_id
    WHERE sj.snapshot_id = ? AND sj.graph_node_id = ?
)
SELECT COALESCE(
    (
        SELECT job_id FROM candidates
        WHERE parent_job_id IS NULL
        ORDER BY created_ts DESC LIMIT 1
    ),
    (
        SELECT parent_job_id FROM candidates
        WHERE parent_job_id IS NOT NULL
        ORDER BY created_ts DESC LIMIT 1
    )
)
"""


class SnapshotJobsStore:
    """CRUD for the ``snapshot_jobs`` bridge table (V8 migration).

    Under the lineage-first snapshot model a snapshot is defined by the set
    of ``(graph_node_id, job_id)`` rows attributed to it here — not by the
    scalar ``jobs.snapshot_id`` column, which now records only the *first*
    snapshot a job appeared in (a useful indexing hint).

    Operations:

    * :meth:`attribute` — add one attribution row. Called on ``done`` for
      every job the runner completed; also called during Fork to inherit
      the parent snapshot's not-forked jobs into the new snapshot.
    * :meth:`get_job_at` — Continue/Fork dispatcher's key predicate: is a
      given graph_node_id already resolved in this snapshot? Returns the
      attributed job_id or None.
    * :meth:`list_attributions` — enumerate a snapshot's contents. Order
      of the underlying rowid is used as a deterministic tie-breaker for
      concurrent writes, not a semantic order.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def attribute(self, snapshot_id: str, job_id: str, graph_node_id: str) -> None:
        """Insert one attribution row. Idempotent (INSERT OR IGNORE)."""

        async def _write(conn: aiosqlite.Connection) -> None:
            from hololab.gateway.artifact_lifecycle import (
                validate_job_references,
                validate_snapshot_writable,
            )

            await validate_snapshot_writable(conn, snapshot_id)
            await validate_job_references(conn, [job_id])
            await conn.execute(
                """
                INSERT OR IGNORE INTO snapshot_jobs
                    (snapshot_id, job_id, graph_node_id)
                VALUES (?, ?, ?)
                """,
                (snapshot_id, job_id, graph_node_id),
            )

        await self._db.write(_write)

    async def attribute_many(self, snapshot_id: str, rows: list[tuple[str, str]]) -> None:
        """Bulk-insert (job_id, graph_node_id) pairs into one snapshot.

        Used at Fork time to promote every "inherited" attribution from
        the parent snapshot into the child. Fast-path over a single
        transaction so a 100-node graph doesn't turn into 100 fsyncs.
        """

        if not rows:
            return

        async def _write(conn):
            await self.attribute_in_transaction(conn, snapshot_id, rows)

        await self._db.write(_write)

    @staticmethod
    async def attribute_in_transaction(conn, snapshot_id, rows):
        from hololab.gateway.artifact_lifecycle import (
            validate_job_references,
            validate_snapshot_writable,
        )

        await validate_snapshot_writable(conn, snapshot_id)
        await validate_job_references(conn, [jid for jid, _ in rows])
        await conn.executemany(
            """
            INSERT OR IGNORE INTO snapshot_jobs
                (snapshot_id, job_id, graph_node_id)
            VALUES (?, ?, ?)
            """,
            [(snapshot_id, job_id, gnode) for job_id, gnode in rows],
        )

    async def get_job_at(
        self,
        snapshot_id: str,
        graph_node_id: str,
        *,
        conn: aiosqlite.Connection | None = None,
    ) -> str | None:
        """Return the ``job_id`` attributed to ``graph_node_id`` in this
        snapshot, or ``None`` if that slot is empty.

        Used both by the Continue/Fork dispatcher (non-None → slot
        taken → Fork; None → Continue) and by upstream input resolution
        (looks up ``handles.list_by_job(job_id)`` to bind an edge's
        source handle to its concrete artifact).

        Fan-out safety: an arrayed<T> slot has one parent + N shard
        rows all attributed to the same (snapshot_id, graph_node_id).
        The parent produces the fanned-in arrayed<T> output; each
        shard produces only its per-element slice. Downstream input
        resolution needs the parent's job_id so
        ``handles.list_by_job`` returns the aggregated output, not a
        single shard's slice.

        Resolution order (COALESCE):
          1. Newest directly-attributed parent (``parent_job_id`` NULL).
          2. Fall back to the ``parent_job_id`` of the newest attributed
             shard when only shards are attributed. Rerun-from used to
             seed inherited snapshots with a shard-only attribution when
             the reuse plan picked the newest job per gnode without
             preferring parents (pre-fix behavior). Falling back to the
             shard's parent heals those snapshots retroactively — the
             parent job row + its aggregate handle still exist in the
             DB, only the bridge row was missing.
        """

        if conn is not None:
            return await self._job_at(conn, snapshot_id, graph_node_id)
        async with self._db.read() as conn:
            return await self._job_at(conn, snapshot_id, graph_node_id)

    async def dispatch_slot_with_head(
        self,
        workflow_id: str,
        snapshot_id: str,
        graph_node_id: str,
    ) -> tuple[str | None, JobState | None, bool, str | None, bool]:
        """Read the head and the attributed producer from the same DB view."""
        from hololab.gateway.artifact_lifecycle import resolve_job_origin
        from hololab.gateway.jobs import JobState

        fields = """job_id,state,parent_job_id,reused_from_job_id,
            CASE WHEN state IN ('failed','cancelled')
                THEN EXISTS (SELECT 1 FROM handles WHERE job_id=jobs.job_id)
                ELSE 0 END"""
        async with self._db.read() as conn:
            rows = await conn.execute_fetchall(
                f"""
                SELECT {fields}, head.snapshot_id,
                       EXISTS (SELECT 1 FROM case_versions WHERE version_id=?)
                FROM (SELECT 1)
                LEFT JOIN jobs ON jobs.job_id=({_ATTRIBUTED_JOB})
                LEFT JOIN (
                    SELECT snapshot_id FROM snapshots WHERE workflow_id=? AND case_id IS NULL
                    ORDER BY created_ts DESC LIMIT 1
                ) AS head ON 1
                """,
                (snapshot_id, snapshot_id, graph_node_id, workflow_id),
            )
            job_id, state_name, parent, reused, has_handle, head, frozen_case_version = rows[0]
            if job_id is None:
                return None, None, True, head, bool(frozen_case_version)
            if parent or reused:
                origin = await resolve_job_origin(conn, job_id)
                rows = await conn.execute_fetchall(
                    f"SELECT {fields} FROM jobs WHERE job_id=?", (origin,)
                )
                if not rows:
                    return None, None, True, head, bool(frozen_case_version)
                job_id, state_name, _, _, has_handle = rows[0]
            state = JobState(state_name)
            retryable = state in (JobState.FAILED, JobState.CANCELLED) and not has_handle
            return job_id, state, retryable, head, bool(frozen_case_version)

    @staticmethod
    async def _job_at(
        conn: aiosqlite.Connection,
        snapshot_id: str,
        graph_node_id: str,
    ) -> str | None:
        async with conn.execute(
            _ATTRIBUTED_JOB,
            (snapshot_id, graph_node_id),
        ) as cur:
            row = await cur.fetchone()
        if not row or row[0] is None:
            return None
        from hololab.gateway.artifact_lifecycle import resolve_job_origin

        return await resolve_job_origin(conn, row[0])

    async def list_attributions(self, snapshot_id: str) -> list[dict[str, str]]:
        """Return ``[{job_id, graph_node_id}]`` for one snapshot."""

        async with (
            self._db.read() as conn,
            conn.execute(
                """
                SELECT job_id, graph_node_id
                FROM snapshot_jobs
                WHERE snapshot_id = ?
                ORDER BY rowid ASC
                """,
                (snapshot_id,),
            ) as cur,
        ):
            rows = await cur.fetchall()
        return [{"job_id": r[0], "graph_node_id": r[1]} for r in rows]

    async def get_latest_snapshot_for_workflow(
        self, workflow_id: str, *, case_id: str | None = None
    ) -> str | None:
        """Return the newest snapshot id for the given workflow (and optional Case), or None.

        When ``case_id`` is None, returns the newest non-Case (legacy) snapshot
        for the workflow (``case_id IS NULL``). When ``case_id`` is provided,
        returns the newest materialized snapshot belonging to that Case.
        """
        if case_id is None:
            sql = """
                SELECT snapshot_id FROM snapshots
                WHERE workflow_id = ? AND case_id IS NULL
                ORDER BY created_ts DESC, rowid DESC
                LIMIT 1
                """
            params: tuple[Any, ...] = (workflow_id,)
        else:
            sql = """
                SELECT snapshot_id FROM snapshots
                WHERE workflow_id = ? AND case_id = ?
                ORDER BY created_ts DESC, rowid DESC
                LIMIT 1
                """
            params = (workflow_id, case_id)

        async with (
            self._db.read() as conn,
            conn.execute(sql, params) as cur,
        ):
            row = await cur.fetchone()
        return row[0] if row else None


# -- log store: append-only line log per job ---------------------------------


class LogStore:
    """Append-only stdout/stderr per job.

    Companion to :class:`JobsStore` — the frontend gets live lines over the
    WS ``log_chunk`` broadcast, but the ``/api/jobs/{id}/log`` REST endpoint
    reads from this table so agents can tail a completed run without holding
    a WebSocket open.

    Every appended line is one row; batched inserts share one transaction
    so a chatty algorithm doesn't turn into a flood of fsyncs.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def append(
        self,
        job_id: str,
        stream: str,
        lines: list[str],
        ts: float | None = None,
    ) -> None:
        """Append one batch of lines. ``ts`` defaults to now."""

        if not lines:
            return
        stamp = ts if ts is not None else time.time()

        async def _write(conn: aiosqlite.Connection) -> None:
            await conn.executemany(
                "INSERT INTO job_logs (job_id, stream, line, ts) VALUES (?, ?, ?, ?)",
                [(job_id, stream, line, stamp) for line in lines],
            )

        await self._db.write(_write)

    async def tail(
        self,
        job_id: str,
        *,
        n: int = 200,
        stream: str = "both",
    ) -> dict[str, Any]:
        """Return the last ``n`` lines for ``job_id`` in one of stdout/stderr/both.

        ``stream="both"`` interleaves in insertion order (matches wall-clock
        ordering of what the algorithm actually printed). Returns
        ``{"lines": [{"stream", "line", "ts"}], "total_returned", "truncated": bool}``.
        """

        stream = stream.lower()
        if stream not in ("stdout", "stderr", "both"):
            raise ValueError(f"stream must be stdout|stderr|both, got {stream!r}")
        if n <= 0:
            return {"lines": [], "total_returned": 0, "truncated": False}

        where = "job_id=?"
        params: list[Any] = [job_id]
        if stream != "both":
            where += " AND stream=?"
            params.append(stream)

        # Fetch the last N rows by autoincrement id, then flip so the caller
        # sees them in append order (oldest first, matching what a user would
        # see if they had watched stdout scroll live).
        async with (
            self._db.read() as conn,
            conn.execute(
                f"""
                SELECT stream, line, ts
                FROM (
                    SELECT id, stream, line, ts
                    FROM job_logs
                    WHERE {where}
                    ORDER BY id DESC
                    LIMIT ?
                ) AS recent
                ORDER BY id ASC
                """,
                (*params, n),
            ) as cur,
        ):
            rows = await cur.fetchall()

        # Count total to say "truncated" if the tail didn't cover everything.
        count_where = where
        async with (
            self._db.read() as conn,
            conn.execute(
                f"SELECT COUNT(*) FROM job_logs WHERE {count_where}",
                tuple(params),
            ) as cur,
        ):
            (total,) = await cur.fetchone()

        return {
            "lines": [{"stream": s, "line": ln, "ts": ts} for s, ln, ts in rows],
            "total_returned": len(rows),
            "truncated": total > len(rows),
        }
