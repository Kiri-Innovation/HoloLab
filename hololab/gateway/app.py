"""FastAPI application: WS endpoints, REST, static, preview proxy.

Composed by :func:`create_app`. The app owns a single :class:`Database`,
:class:`NodeRegistry`, :class:`JobsStore`, :class:`HandleBook`, and
:class:`FrontendHub`; these are all attached to ``app.state``.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import gc
import json
import os
import secrets
import sqlite3
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiosqlite
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware.gzip import GZipMiddleware
from starlette.websockets import WebSocketState

from hololab import PROTOCOL_V_MAX, PROTOCOL_V_MIN
from hololab.gateway.derived_cache import DerivedPreviewCache
from hololab.gateway.device_bindings import (
    DeviceBindingConflict,
    DeviceBindingPatch,
    DeviceBindingStore,
)
from hololab.gateway.execution import (
    DispatchError,
    WorkflowRunError,
    dispatch_graph_node,
    run_snapshot,
)
from hololab.gateway.handles import Handle, HandleBook
from hololab.gateway.hub import FrontendHub
from hololab.gateway.jobs import Job, JobState, JobStateMachine, event_from_transition
from hololab.gateway.library import Library
from hololab.gateway.library import router as library_router
from hololab.gateway.library_config import LibraryConfig
from hololab.gateway.library_distribution import router as library_distribution_router
from hololab.gateway.library_distribution import scheduler, signal_work
from hololab.gateway.library_download import router as library_download_router
from hololab.gateway.library_gc import gc_loop
from hololab.gateway.library_gc import router as library_gc_router
from hololab.gateway.library_management import router as library_management_router
from hololab.gateway.library_relay import router as library_relay_router
from hololab.gateway.library_transfers import router as library_transfers_router
from hololab.gateway.metrics import (
    DEFAULT_SAMPLE_INTERVAL_S as METRICS_SAMPLE_INTERVAL_S,
)
from hololab.gateway.metrics import (
    MetricsStore,
    metrics_to_dict,
)
from hololab.gateway.models import (
    HandleInfo as HandleInfoOut,
)
from hololab.gateway.models import (
    HandleSummary,
    HealthResponse,
    JobDetail,
    JobRow,
    LogTail,
    NodeInfo,
    OverviewResponse,
    RestoreResult,
    RunSummary,
    SnapshotDeleteResult,
    SnapshotDeletionPreview,
    WorkflowDeleteResult,
    WorkflowSaveResult,
)
from hololab.gateway.models import (
    SnapshotDetail as SnapshotDetailOut,
)
from hololab.gateway.models import (
    WorkflowDetail as WorkflowDetailOut,
)
from hololab.gateway.models import (
    WorkflowSummary as WorkflowSummaryOut,
)
from hololab.gateway.proxy import proxy_get, strip_workspace_prefix
from hololab.gateway.registry import (
    JobsStore,
    LogStore,
    NodeAuthError,
    NodeRegistry,
    SnapshotJobsStore,
    finalize_stale_orphaned_jobs,
    mark_stuck_jobs_orphaned,
    mark_stuck_jobs_orphaned_for_node,
    reset_all_online_flags,
)
from hololab.gateway.run_adoption import AdoptRun, adopt, require_operator
from hololab.gateway.run_timing import browser_timing_id, queue_job_link
from hololab.gateway.run_timing import install as install_run_timing
from hololab.gateway.spa_staticfiles import SPAStaticFiles
from hololab.gateway.tunnel import TunnelConnection, TunnelRegistry
from hololab.gateway.workflows import (
    WorkflowConflict,
    WorkflowGraph,
    WorkflowPreconditionRequired,
    WorkflowStore,
    agent_graph_dict,
    packs_by_key_from_catalog,
    resolve_handle_output_tags,
)
from hololab.logging import get_logger
from hololab.package_identity import (
    offered_identity,
    same_package,
    validate_graph_identities,
    validate_identity,
)
from hololab.paths import frontend_dist_dir, gateway_sqlite_path
from hololab.persistence.db import open_database
from hololab.persistence.diagnostics import phase
from hololab.protocol import (
    ArtifactDeleteResp,
    EnvironmentUpdated,
    HandleCheckResp,
    HandleLocateReq,
    HandleLocateResp,
    HandleRegister,
    Heartbeat,
    JobAck,
    JobAssign,
    JobDone,
    JobFail,
    JobLog,
    JobProgress,
    JobStarted,
    JobUpdate,
    LogChunk,
    NodeConfigGetReq,
    NodeConfigGetResp,
    NodeConfigSetReq,
    NodeConfigSetResp,
    NodeMetrics,
    NodeOffline,
    NodeOnline,
    PacksUpdated,
    PreviewReady,
    Register,
    RegisterErr,
    RegisterOk,
    WorkflowChanged,
    WorkflowUpdated,
    decode,
    encode,
    negotiate_version,
)
from hololab.protocol.messages import JobFailReason, PackInventoryEntry

log = get_logger("gateway")

# Heartbeat timeout — see docs/architecture.md#connection-topology.
HEARTBEAT_DEAD_SECONDS = 45.0
HEARTBEAT_SWEEP_INTERVAL = 5.0
# ``central-status`` is presentation-only.  The registry client has its own
# per-request timeout, but this wall-clock guard protects the HTTP endpoint
# from DNS/TLS stalls and from a worker waiting on a stuck request.
CENTRAL_STATUS_DEADLINE_S = 10.0


def _compact_node_online_frame(session: Any, *, v: int | None = None) -> str:
    """Compact ``node_online`` frame (name/version/manifest_hash only).

    Frontends ignore full pack bodies on WS ``node_online`` and call
    ``GET /api/pack-catalog`` / ``GET /api/nodes``. Sending the full
    ``session.packs`` (~2.5 MB with ``PackContent`` display trees) on every
    ``environment_updated`` stalled ``encode()`` and ``hub.pump()`` zlib
    compression on the main event loop.
    """
    return encode(
        "node_online",
        NodeOnline(
            node_id=session.node_id,
            node_name=session.node_name,
            packs=[
                PackInventoryEntry(name=p.name, version=p.version, manifest_hash=p.manifest_hash)
                for p in session.packs
            ],
        ),
        v=session.protocol_v if v is None else v,
    )


def _encode_json_bytes(data: Any) -> bytes:
    """Serialize plain JSON structures off the event loop without FastAPI's jsonable_encoder."""
    try:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError):
        from fastapi.encoders import jsonable_encoder

        return json.dumps(jsonable_encoder(data), ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )


_ENV_BROADCAST_DEBOUNCE_S = 0.25


def _cancel_env_broadcast(app: FastAPI, node_id: str) -> None:
    tasks: dict[str, asyncio.Task[None]] | None = getattr(app.state, "env_broadcast_tasks", None)
    if not tasks:
        return
    prior = tasks.pop(node_id, None)
    if prior is not None and not prior.done():
        prior.cancel()


def _schedule_env_broadcast(
    app: FastAPI, hub: FrontendHub, registry: NodeRegistry, session: Any
) -> None:
    """Coalesce bursts of per-pack ``environment_updated`` frames into one ``node_online``."""
    tasks: dict[str, asyncio.Task[None]] | None = getattr(app.state, "env_broadcast_tasks", None)
    if tasks is None:
        tasks = {}
        app.state.env_broadcast_tasks = tasks
    node_id = session.node_id
    _cancel_env_broadcast(app, node_id)

    async def _flush() -> None:
        try:
            await asyncio.sleep(_ENV_BROADCAST_DEBOUNCE_S)
            if registry.get_session(node_id) is not session:
                return
            hub.broadcast(_compact_node_online_frame(session))
        except asyncio.CancelledError:
            raise
        finally:
            if tasks.get(node_id) is asyncio.current_task():
                tasks.pop(node_id, None)

    tasks[node_id] = asyncio.create_task(_flush(), name=f"hololab-env-broadcast-{node_id}")


def _central_unknown(keys: list[str], reason: str) -> dict[str, dict]:
    return {key: {"state": "unknown", "reason": reason} for key in keys}


async def _refresh_central_comparisons(app: FastAPI, catalog: list[dict], keys: list[str]) -> None:
    """Refresh catalog comparison annotations without holding a catalog read."""

    from hololab.gateway.central_status import compare

    registry: NodeRegistry = app.state.registry
    sources = [
        source
        for session in registry.all_sessions()
        for source in getattr(session, "pack_sources", [])
    ]
    refresh_key = tuple(keys)
    try:
        try:
            values = await asyncio.wait_for(
                asyncio.to_thread(
                    compare,
                    keys,
                    catalog,
                    sources,
                    app.state.central_status_cache,
                    refresh=False,
                ),
                timeout=CENTRAL_STATUS_DEADLINE_S,
            )
        except asyncio.TimeoutError:
            values = _central_unknown(keys, "registry comparison timed out")
        app.state.central_status_cache.store_comparisons(keys, sources, values)
    finally:
        app.state.central_status_refreshes.discard(refresh_key)


async def _catalog_with_central(app: FastAPI, catalog: list[dict]) -> list[dict]:
    """Attach cached registry comparison data, refreshing stale data in background.

    A cold catalog has no useful display annotation, so it performs one
    bounded refresh.  Thereafter reads return immediately with the last
    result while a stale cache is renewed in the background.
    """

    from hololab.package_identity import canonical_name

    keys = [f"{canonical_name(pack['name'])}@{pack['version']}" for pack in catalog]
    registry: NodeRegistry = app.state.registry
    sources = [
        source
        for session in registry.all_sessions()
        for source in getattr(session, "pack_sources", [])
    ]
    cache = app.state.central_status_cache
    values, refresh_needed = cache.comparison_snapshot(keys, sources)
    if refresh_needed:
        refresh_key = tuple(keys)
        if not values:
            # First paint favors a correct status over "unknown", but remains
            # subject to the same total deadline as the explicit refresh API.
            await _refresh_central_comparisons(app, catalog, keys)
            values, _ = cache.comparison_snapshot(keys, sources)
        elif refresh_key not in app.state.central_status_refreshes:
            app.state.central_status_refreshes.add(refresh_key)
            task = asyncio.create_task(
                _refresh_central_comparisons(app, catalog, keys),
                name="hololab-central-status-refresh",
            )
            app.state.central_status_tasks.add(task)
            task.add_done_callback(app.state.central_status_tasks.discard)
    for pack, key in zip(catalog, keys, strict=True):
        pack["central"] = values.get(
            key,
            {"state": "unknown", "reason": "registry comparison unavailable", "checked_at": None},
        )
    return catalog


# Orphan-finaliser grace window — how long an ``orphaned`` row can sit
# in the DB before the sweeper flips it to ``interrupted``. Sized to
# cover a slow node restart on top of a gateway restart: the operator
# doesn't lose recoverable work just because their node daemon took
# 90 seconds to come back. The finaliser also holds off entirely for
# the first ``ORPHAN_GRACE_S`` seconds after gateway startup so it
# doesn't race the initial reconnect wave.
ORPHAN_GRACE_S = 300.0
ORPHAN_FINALIZER_INTERVAL_S = 30.0


def create_app(
    *,
    db_path: Path | None = None,
    library_config: LibraryConfig | None = None,
    workflows_dir: Path | None = None,
    workflow_config_path: Path | None = None,
) -> FastAPI:
    """Construct the FastAPI app. Called by CLI or tests.

    When ``HOLOLAB_DEV=1`` is set in the environment, the ``/`` static mount
    is skipped so that a stale frontend/dist never masks a running Vite dev
    server at :5173. In dev mode you always browse to :5173, not :8828.
    """

    app = FastAPI(title="HoloLab Gateway", version="0.0.1")
    app.state.run_maintenance_token = os.environ.pop("HOLOLAB_RUN_MAINTENANCE_TOKEN", None)
    install_run_timing(
        app, db_path or gateway_sqlite_path(), os.getenv("HOLOLAB_RUN_TIMING") == "1"
    )

    @app.exception_handler(sqlite3.IntegrityError)
    async def namespace_conflict(request, exc):
        if str(exc) == "artifact migration maintenance freeze":
            return JSONResponse(
                status_code=503,
                headers={"Retry-After": "30"},
                content={
                    "detail": {
                        "code": "artifact_migration_maintenance",
                        "message": "Artifact migration maintenance is in progress; retry after it completes.",
                    }
                },
            )
        if str(exc).startswith("Library directory operation is pending"):
            return JSONResponse(status_code=409, content={"detail": str(exc)})
        raise exc

    from hololab.persistence.diagnostics import LatencyMiddleware, enabled, monitor_loop

    if enabled():
        app.add_middleware(LatencyMiddleware)

    dev_mode = os.environ.get("HOLOLAB_DEV") == "1"
    app.state.dev_mode = dev_mode

    @app.on_event("startup")
    async def _startup() -> None:
        path = db_path or gateway_sqlite_path()
        db = await open_database(path)
        # Type definitions are process-local objects, but their parsed
        # catalogue is restart-safe in this gateway-owned SQLite database.
        from hololab import type_registry

        type_registry.registry.bind_persistent_cache(path)
        from hololab.node.config import node_config_path

        if node_config_path().is_file():
            await asyncio.to_thread(_reload_gateway_types)
        await reset_all_online_flags(db)
        # Any job that was in-flight when the previous gateway died
        # gets a *recoverable* ``orphaned`` marker so the register-
        # time reconciler can hoist it back to ``running`` if the
        # node's subprocess is still alive. The historic behaviour
        # (mark every in-flight row ``interrupted`` immediately) blew
        # away work by the shovelful on dev-time bounces. Finalisation
        # of stragglers now lives in the background ``_orphan_finalizer``
        # task below — see also ``mark_stuck_jobs_orphaned``.
        orphaned_count = await mark_stuck_jobs_orphaned(db)
        if orphaned_count:
            log.info(
                "startup sweep marked in-flight jobs as orphaned "
                "(reconciled on node reconnect; finalized after grace window)",
                count=orphaned_count,
            )
        # Record the startup wallclock so the finaliser can hold off
        # for at least ``ORPHAN_GRACE_S`` seconds before touching any
        # orphaned rows. Nodes reconnect asynchronously — bouncing the
        # UI to "interrupted" a heartbeat later would be exactly the
        # kind of destructive default we're fixing.
        app.state.gateway_started_ts = time.time()

        if enabled():
            app.state.latency_task = asyncio.create_task(monitor_loop(), name="latency-monitor")
        elif os.environ.get("HOLOLAB_LOOP_SAMPLES") == "1":

            async def sample_loop():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(monitor_loop(), timeout=900)

            app.state.latency_task = asyncio.create_task(sample_loop(), name="latency-monitor")

        app.state.db = db
        try:
            config = library_config or LibraryConfig.from_env(
                default_root=db_path.parent / "staging" if db_path is not None else None
            )
            app.state.library = Library(db, config)
            await app.state.library.startup()
        except BaseException:
            await db.close()
            raise
        app.state.registry = NodeRegistry(db)
        app.state.tunnels = TunnelRegistry()
        # Kept on the registry so proxy_get remains usable by the pack-asset
        # routes and by unit tests without threading FastAPI through it.
        app.state.registry.tunnels = app.state.tunnels
        app.state.registry.derived_preview_cache = DerivedPreviewCache()
        app.state.jobs_store = JobsStore(db)
        app.state.snapshot_jobs = SnapshotJobsStore(db)
        app.state.logs = LogStore(db)
        app.state.handles = HandleBook(db)
        # Per-handle chip-facts memoize. Populated lazily on the first
        # graph GET that names a given handle; invalidated on tombstone
        # (see the two ``mark_deleted`` call sites below). See
        # :class:`~hololab.gateway.handle_summary.HandleSummaryCache`.
        from hololab.gateway.handle_summary import HandleSummaryCache

        app.state.summary_cache = HandleSummaryCache()
        app.state.workflows = WorkflowStore(
            db,
            recipe_root=None
            if os.environ.get("HOLOLAB_RECIPE_AUTHORITY") == "db"
            else Path(os.environ.get("HOLOLAB_WORKFLOW_ROOT", str(path.parent / "workflows"))),
            catalog=lambda: app.state.registry.catalog_json(),
        )
        if app.state.workflows.file_authority:
            await app.state.workflows.file_authority.recover_all()
        from hololab.gateway.workflow_files import WorkflowFiles
        from hololab.node.config import load_node_config

        def workflow_config():
            return load_node_config(workflow_config_path)

        root = workflows_dir or (
            path.parent / "workflow-files"
            if db_path and workflow_config_path is None
            else workflow_config().workflows_dir
        )
        app.state.workflow_files = WorkflowFiles(app.state.workflows, root)
        app.state.workflows.workflow_files = app.state.workflow_files

        async def workflow_file_changed(wid, document, rev):
            metadata = await app.state.workflow_files.metadata(wid)
            metadata.pop("id", None)
            metadata.pop("rev", None)
            app.state.hub.broadcast(
                encode(
                    "workflow_changed",
                    WorkflowChanged(
                        id=wid,
                        rev=rev,
                        name=document.name,
                        graph=document.graph.model_dump(mode="json", exclude_none=True),
                        **metadata,
                    ),
                )
            )

        app.state.workflow_files.on_changed = workflow_file_changed

        async def workflow_file_missing(wid, rev):
            document = app.state.workflow_files.documents[wid]
            metadata = await app.state.workflow_files.metadata(wid)
            metadata.pop("id", None)
            metadata.pop("rev", None)
            app.state.hub.broadcast(
                encode(
                    "workflow_changed",
                    WorkflowChanged(
                        id=wid,
                        rev=rev,
                        name=document.name,
                        graph=document.graph.model_dump(mode="json", exclude_none=True),
                        **metadata,
                    ),
                )
            )

        app.state.workflow_files.on_missing = workflow_file_missing

        async def workflow_file_saved(wid, document, rev):
            app.state.hub.broadcast(
                encode(
                    "workflow_changed",
                    WorkflowChanged(
                        id=wid,
                        rev=rev,
                        name=document.name,
                        graph=document.graph.model_dump(mode="json", exclude_none=True),
                        saved=True,
                    ),
                )
            )

        async def workflow_file_save_error(wid, error):
            document = app.state.workflow_files.documents[wid]
            app.state.hub.broadcast(
                encode(
                    "workflow_changed",
                    WorkflowChanged(
                        id=wid,
                        rev=app.state.workflow_files.revisions[wid],
                        name=document.name,
                        graph=document.graph.model_dump(mode="json", exclude_none=True),
                        error=error,
                    ),
                )
            )

        app.state.workflow_files.on_saved = workflow_file_saved
        app.state.workflow_files.on_save_error = workflow_file_save_error
        await app.state.workflow_files.scan()
        app.state.workflow_files_task = asyncio.create_task(app.state.workflow_files.watch())
        if workflows_dir is None and (db_path is None or workflow_config_path is not None):
            app.state.workflow_config_task = asyncio.create_task(
                app.state.workflow_files.config_loop(workflow_config)
            )
        from hololab.gateway.workflow_reads import (
            PackUsageIndex,
            prepare_read_indexes,
            usage_catalog_revision,
        )

        await prepare_read_indexes(db)
        app.state.pack_usage = PackUsageIndex(
            app.state.workflows,
            lambda keys: app.state.registry.catalog_json(keys=keys),
            lambda keys: usage_catalog_revision(app.state.registry, keys),
        )
        app.state.hub = FrontendHub()
        await start_cases(app)
        # A gateway restart loses the in-memory fan-out pool.  Any parent
        # that was terminalised before a prior process died can therefore
        # have PENDING shard rows that no scheduler will ever dispatch.
        # Repair that invariant before accepting new work.  This only changes
        # never-dispatched children; assigned/running rows remain recoverable
        # through the orphan/reconcile path below.
        repaired_children = (
            await app.state.jobs_store.terminalize_pending_children_of_terminal_parents()
        )
        if repaired_children:
            log.warning(
                "startup repaired pending fanout children of terminal parents",
                count=len(repaired_children),
            )
        # In-memory rolling metrics per compute node — powers the
        # "server pulse" panel that fills the inspector when the
        # canvas selection is empty. Deliberately not persisted to
        # SQLite; a gateway restart re-fills the buffer from live
        # traffic within a minute. See hololab/gateway/metrics.py.
        app.state.metrics = MetricsStore()
        # Registry content changes infrequently; the comparison endpoint owns
        # its short-lived cache so it can never delay normal pack discovery.
        from hololab.gateway.central_status import CentralStatusCache

        app.state.central_status_cache = CentralStatusCache()
        app.state.central_status_refreshes: set[tuple[str, ...]] = set()
        app.state.central_status_tasks: set[asyncio.Task[None]] = set()
        # Correlation futures for gateway↔node request/response frames.
        # Keys: req_id (str); values: the future the REST handler awaits.
        # Populated when the gateway sends a request frame, drained by
        # _dispatch_node_frame when the matching _resp arrives.
        app.state.pending_config_replies: dict[str, asyncio.Future[Any]] = {}
        app.state.pending_path_browses = {}
        app.state.pending_parameter_preparations = {}
        app.state.pending_code_identities = {}
        app.state.pending_case_data_identities = {}
        app.state.pending_capabilities = {}
        app.state.pending_pack_status = {}
        app.state.pending_pack_installs = {}
        app.state.pending_pack_reloads = {}
        app.state.path_browse_locks = {}
        app.state.pending_resource_lenses = {}
        app.state.pending_process_terminations = {}
        app.state.resource_lens_locks = {}
        app.state.resource_lens_cache = {}
        app.state.pending_handle_checks: dict[str, asyncio.Future[Any]] = {}
        app.state.pending_artifact_deletes: dict[str, asyncio.Future[Any]] = {}
        app.state.env_broadcast_tasks: dict[str, asyncio.Task[None]] = {}

        app.state.library_gc_event = asyncio.Event()
        app.state.library_gc_task = asyncio.create_task(gc_loop(app), name="library-gc")
        app.state.library_schedule_event = asyncio.Event()
        app.state.library_scheduler_task = asyncio.create_task(
            scheduler(app), name="library-scheduler"
        )

        app.state.heartbeat_task = asyncio.create_task(
            _heartbeat_sweeper(app), name="hololab-heartbeat-sweeper"
        )
        app.state.orphan_finalizer_task = asyncio.create_task(
            _orphan_finalizer(app), name="hololab-orphan-finalizer"
        )
        from hololab.gateway.flops_waits import FlopsWaitManager

        app.state.flops_waits = FlopsWaitManager(
            db=app.state.db,
            jobs_store=app.state.jobs_store,
            handles=app.state.handles,
        )
        await app.state.flops_waits.startup()
        observers = getattr(app.state.hub, "_job_observers", None)
        if observers is None:
            observers = []
            app.state.hub._job_observers = observers
        observers.append(app.state.flops_waits.notify_job_update)
        log.info(
            "gateway started",
            db=str(path),
            frontend=("dev-mode (Vite at :5173)" if dev_mode else _frontend_status()),
        )
        if os.environ.get("PYTEST_CURRENT_TEST") is None:
            gc.collect()
            gc.freeze()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        if os.environ.get("PYTEST_CURRENT_TEST") is None:
            gc.unfreeze()
        await stop_cases(app)
        app.state.workflow_files.stop_event.set()
        await app.state.workflow_files.close()
        env_tasks = list(getattr(app.state, "env_broadcast_tasks", {}).values())
        for task in env_tasks:
            task.cancel()
        if env_tasks:
            await asyncio.gather(*env_tasks, return_exceptions=True)
        for attr in (
            "workflow_files_task",
            "workflow_config_task",
            "heartbeat_task",
            "orphan_finalizer_task",
            "latency_task",
            "library_scheduler_task",
            "library_gc_task",
        ):
            task = getattr(app.state, attr, None)
            if task is not None:
                if attr not in ("workflow_files_task", "workflow_config_task"):
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        flops_waits = getattr(app.state, "flops_waits", None)
        if flops_waits is not None:
            await flops_waits.shutdown()
        library = getattr(app.state, "library", None)
        if library is not None:
            library.close()
        db = getattr(app.state, "db", None)
        if db is not None:
            await db.close()
        log.info("gateway stopped")

    # Routes MUST be registered before the ``/`` static mount, since starlette
    # dispatches in registration order and a ``Mount("/")`` catches every path.
    from hololab.gateway.artifact_migrations import router as artifact_migrations_router
    from hololab.gateway.cases import router as cases_router
    from hololab.gateway.cases import start_cases, stop_cases

    app.include_router(cases_router)
    app.include_router(artifact_migrations_router)
    app.include_router(library_management_router)
    app.include_router(library_download_router)
    app.include_router(library_gc_router)
    app.include_router(library_router)
    app.include_router(library_transfers_router)
    app.include_router(library_relay_router)
    from hololab.gateway.flops_waits import router as flops_waits_router

    app.include_router(flops_waits_router)
    app.include_router(library_distribution_router)
    _mount_routes(app)
    if not dev_mode:
        _mount_static(app)
    else:
        _mount_dev_landing(app)
    # The submission guard persists the JSON receipt. Compress only after
    # that receipt has been read and stored as text.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    from hololab.gateway.run_boundary import RunBoundary

    app.add_middleware(RunBoundary, gateway=app)
    return app


def _frontend_status() -> str:
    """Short string describing whether a built frontend is present."""

    return "bundled dist" if frontend_dist_dir() is not None else "no dist (placeholder page)"


# ---------------------------------------------------------------------------
# Static + placeholder
# ---------------------------------------------------------------------------


def _mount_static(app: FastAPI) -> None:
    """Mount the built React app at ``/``. Fall back to a placeholder in dev."""

    dist = frontend_dist_dir()
    if dist is not None:
        # Static mount must come AFTER the /api and /ws routes; StaticFiles
        # gets registered here but resolved after specific routes.
        # SPAStaticFiles adds an ``index.html`` fallback for extensionless
        # 404s so path-based routes (``/w/<id>``, ``/artifacts``) refresh /
        # deep-link to the SPA shell instead of returning 404.
        app.mount(
            "/",
            SPAStaticFiles(directory=str(dist), html=True),
            name="frontend",
        )
    else:

        @app.get("/", response_class=HTMLResponse)
        async def _placeholder() -> str:  # pragma: no cover — trivial
            return _PLACEHOLDER_HTML


def _mount_dev_landing(app: FastAPI) -> None:
    """In HOLOLAB_DEV=1 mode, browsing :8828 shows a helper page pointing to Vite."""

    @app.get("/", response_class=HTMLResponse)
    async def _dev_landing() -> str:  # pragma: no cover — trivial
        return _DEV_LANDING_HTML


_DEV_LANDING_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>HoloLab (dev)</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 640px; margin: 4em auto; padding: 0 1em; color: #333; }
  code { background: #f2f2f2; padding: 2px 5px; border-radius: 3px; }
  a { color: #06c; font-weight: 600; }
</style></head>
<body>
  <h1>HoloLab is running in dev mode.</h1>
  <p>The gateway is on <code>:8828</code>. For UI development, open the Vite dev server:</p>
  <p><a href="http://127.0.0.1:5173">http://127.0.0.1:5173</a></p>
  <p>Vite proxies <code>/api</code>, <code>/proxy</code>, and <code>/ws</code> back to this gateway.
  Restart <code>hololab dev</code> without <code>HOLOLAB_DEV=1</code> to serve the bundled dist here instead.</p>
</body></html>
"""


_PLACEHOLDER_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>HoloLab</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 720px; margin: 4em auto; padding: 0 1em; color: #333; }
  code { background: #f2f2f2; padding: 2px 5px; border-radius: 3px; }
  a { color: #06c; }
</style></head>
<body>
  <h1>HoloLab gateway is running.</h1>
  <p>The frontend has not been built. From the repo root, run:</p>
  <pre><code>cd hololab/frontend
npm install
npm run build</code></pre>
  <p>Then restart the gateway.</p>
  <p>API endpoints:
    <a href="/api/health">/api/health</a> ·
    <a href="/api/nodes">/api/nodes</a> ·
    <a href="/api/jobs">/api/jobs</a>
  </p>
</body></html>
"""


# ---------------------------------------------------------------------------
# Routes: REST + WS
# ---------------------------------------------------------------------------


def _mount_routes(app: FastAPI) -> None:
    @app.get(
        "/api/health",
        response_model=HealthResponse,
        tags=["meta"],
        summary="Liveness + protocol version probe.",
    )
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": "0.0.1",
            "protocol_v_min": PROTOCOL_V_MIN,
            "protocol_v_max": PROTOCOL_V_MAX,
            "ts": time.time(),
        }

    @app.get(
        "/api/overview",
        response_model=OverviewResponse,
        tags=["meta"],
        summary="One-call system snapshot for agents / dashboards.",
    )
    async def overview() -> dict[str, Any]:
        """Aggregates ``/api/health`` + ``/api/nodes`` + workflow rollup
        + recent-job counts. An agent asking "what's the state of my
        system right now?" should hit this endpoint first."""

        registry: NodeRegistry = app.state.registry
        workflows_store: WorkflowStore = app.state.workflows
        jobs_store: JobsStore = app.state.jobs_store

        nodes = await registry.as_summary_json()

        # Workflow counts by last-run rollup — reuses list_workflows shape.
        drafts = await workflows_store.list_drafts()
        by_state: dict[str, int] = {}
        for row in drafts:
            snapshots = await workflows_store.list_snapshots_for_workflow(row["workflow_id"])
            if not snapshots:
                by_state["never_run"] = by_state.get("never_run", 0) + 1
                continue
            jobs = await jobs_store.list_by_snapshot(snapshots[0].snapshot_id)
            if not jobs:
                rollup = "pending"
            elif any(j["state"] == "failed" for j in jobs):
                rollup = "failed"
            elif all(j["state"] == "done" for j in jobs):
                rollup = "done"
            elif any(j["state"] in ("running", "assigned") for j in jobs):
                rollup = "running"
            else:
                rollup = "pending"
            by_state[rollup] = by_state.get(rollup, 0) + 1

        recent = await jobs_store.list_recent(limit=20)
        counts_by_state: dict[str, int] = {}
        for j in recent:
            counts_by_state[j["state"]] = counts_by_state.get(j["state"], 0) + 1

        return {
            "version": "0.0.1",
            "ts": time.time(),
            "nodes": nodes,
            "workflows": {"total": len(drafts), "by_last_run_state": by_state},
            "jobs": {"counts_by_state": counts_by_state, "recent": recent},
        }

    @app.get(
        "/api/nodes",
        response_model=list[NodeInfo],
        tags=["nodes"],
        summary="Currently-connected compute nodes with GPU and pack inventory.",
    )
    async def list_nodes() -> list[dict[str, Any]]:
        registry: NodeRegistry = app.state.registry
        return await registry.as_summary_json()

    @app.get(
        "/api/nodes/metrics/history",
        tags=["nodes"],
        summary="Rolling CPU / memory / GPU history for every known compute node.",
    )
    async def get_metrics_history(since: float | None = None) -> dict[str, Any]:
        """Return one hour of fine-grained samples for the pulse panel.

        Every buffered node appears as a key in ``nodes``, mapped to
        its oldest-first list of samples. ``since`` (seconds since the
        epoch) narrows the response to samples strictly newer than the
        cutoff — the frontend uses this to catch up after a WS reconnect
        without re-downloading the entire hour.
        """

        metrics: MetricsStore = app.state.metrics
        raw = metrics.all_history(since=since)
        return {
            "sample_interval_s": METRICS_SAMPLE_INTERVAL_S,
            "nodes": {nid: [metrics_to_dict(s) for s in samples] for nid, samples in raw.items()},
        }

    @app.post("/api/nodes/{node_id}/resources/processes/terminate", tags=["nodes"])
    async def terminate_resource_process(
        node_id: str, body: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        from hololab.node.process_control import local_identity
        from hololab.protocol.messages import ProcessTerminateReq

        pid, token = body.get("pid"), body.get("token")
        if type(pid) is not int or not isinstance(token, str) or not token:
            raise HTTPException(status_code=400, detail="pid and confirmation token are required")
        session = app.state.registry.get_session(node_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Compute node is offline")
        cached = next(
            (
                c
                for key in (node_id, (node_id, "gpu"), (node_id, "cpu"), (node_id, "mem"))
                if (c := app.state.resource_lens_cache.get(key))
                and any(
                    p.get("pid") == pid and p.get("termination_token") == token
                    for p in c[2].get("processes", [])
                )
            ),
            None,
        )
        confirmed = (
            next(
                (
                    p
                    for p in cached[2].get("processes", [])
                    if p.get("pid") == pid and p.get("termination_token") == token
                ),
                None,
            )
            if cached and cached[0] is session
            else None
        )
        if not confirmed or not confirmed.get("cmdline"):
            raise HTTPException(status_code=409, detail="Confirmation is stale; refresh the lens")
        req_id = str(uuid.uuid4())
        peer = request.client.host if request.client else "unknown"
        audit = {
            "request_id": req_id,
            "actor": "unauthenticated",
            "peer_ip": peer,
            "node_id": node_id,
            "pid": pid,
            "confirmed_cmdline": confirmed["cmdline"],
            "metric": cached[2].get("metric", "vram"),
        }
        # No account identity exists on the current node-control REST surface.
        log.warning("gpu_process_termination_requested", **audit, at=time.time())
        lock = app.state.resource_lens_locks.setdefault(node_id, asyncio.Lock())
        async with lock:
            try:
                response = await _await_node_reply(
                    app,
                    session,
                    "process_terminate_req",
                    ProcessTerminateReq(
                        req_id=req_id, pid=pid, token=token, gateway_identity=local_identity()
                    ),
                    req_id,
                    pending_key="pending_process_terminations",
                    timeout_s=12,
                )
                data = response["data"]
                log.warning("gpu_process_termination_result", **audit, at=time.time(), result=data)
                return data
            except HTTPException as exc:
                log.warning(
                    "gpu_process_termination_unconfirmed",
                    **audit,
                    at=time.time(),
                    status=exc.status_code,
                    reason=str(exc.detail),
                )
                raise
            finally:
                # A successful kill must not be followed by the old five-second snapshot.
                app.state.resource_lens_cache.pop(node_id, None)
                for metric in ("gpu", "cpu", "mem"):
                    app.state.resource_lens_cache.pop((node_id, metric), None)

    @app.get("/api/nodes/{node_id}/paths", tags=["nodes"])
    async def browse_node_paths(
        node_id: str, path: str = "/", prefix: str = "", offset: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        from pydantic import ValidationError

        from hololab.protocol.messages import PathBrowseReq

        if node_id == "gateway":
            from hololab.node.path_browser import list_path

            data = await asyncio.to_thread(list_path, path, prefix, offset, limit)
            if data.get("error"):
                raise HTTPException(data.get("status", 400), data["error"])
            return {"node_id": node_id, **data}
        session = app.state.registry.get_session(node_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Compute node is offline")
        req_id = str(uuid.uuid4())
        try:
            payload = PathBrowseReq(
                req_id=req_id, path=path, prefix=prefix, offset=offset, limit=limit
            )
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail="Invalid path browsing parameters") from exc
        lock = app.state.path_browse_locks.setdefault(node_id, asyncio.Lock())
        async with lock:
            reply = await _await_node_reply(
                app,
                session,
                "path_browse_req",
                payload,
                req_id,
                pending_key="pending_path_browses",
                timeout_s=5,
            )
        data = reply["data"]
        if data.get("error"):
            raise HTTPException(status_code=data.get("status", 400), detail=data["error"])
        return {"node_id": node_id, **data}

    @app.get("/api/nodes/{node_id}/resources/{metric}", tags=["nodes"])
    async def get_vram_lens(node_id: str, metric: str) -> dict[str, Any]:
        from hololab.protocol.messages import ResourceLensReq

        if metric not in ("cpu", "mem", "gpu", "vram"):
            raise HTTPException(status_code=400, detail="Unsupported resource metric")
        cache_key = node_id if metric == "vram" else (node_id, metric)
        session = app.state.registry.get_session(node_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Compute node is offline")
        # Coalesce concurrent viewers and bound repeated sampling to once per 5s.
        lock = app.state.resource_lens_locks.setdefault(node_id, asyncio.Lock())
        async with lock:
            cached = app.state.resource_lens_cache.get(cache_key)
            if cached and cached[0] is session and time.monotonic() - cached[1] < 5:
                return cached[2]
            req_id = str(uuid.uuid4())
            response = await _await_node_reply(
                app,
                session,
                "resource_lens_req",
                ResourceLensReq(req_id=req_id, metric=metric),
                req_id,
                pending_key="pending_resource_lenses",
                timeout_s=10,
            )
            if response["data"].get("metric", "vram") != metric:
                raise HTTPException(
                    status_code=409, detail="Compute node needs upgrading for this resource metric"
                )
            data = {"node_id": node_id, **response["data"]}
            app.state.resource_lens_cache[cache_key] = (session, time.monotonic(), data)
            return data

    @app.get(
        "/api/nodes/{node_id}/config",
        tags=["nodes"],
        summary="Read the node's live effective config (workspace + file server + …).",
    )
    async def get_node_config(node_id: str) -> dict[str, Any]:
        """Forwards a ``node_config_get_req`` down the WS and returns the reply.

        Returns 404 if the node isn't currently connected. Times out
        after 5s with 504 — the WS should reply near-instantly since
        the node just reads its own in-memory config.
        """

        registry: NodeRegistry = app.state.registry
        session = registry.get_session(node_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"node {node_id!r} is not connected")

        req_id = str(uuid.uuid4())
        resp = await _await_config_reply(
            app, session, "node_config_get_req", NodeConfigGetReq(req_id=req_id), req_id
        )
        return {"node_id": node_id, "config": resp.get("config", {})}

    @app.patch(
        "/api/nodes/{node_id}/config",
        tags=["nodes"],
        summary="Apply a partial config update to the node (workspace_root, legacy roots, …).",
    )
    async def patch_node_config(node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Body: ``{patch: {field: value, …}}`` — only editable fields are honoured.

        Editable: ``workspace_root``, ``legacy_workspace_roots``,
        ``pack_dirs``, ``install_dir``, ``node_name``, ``advertised_url``,
        ``flops_executor_id``, ``envs`` (whole-map replacement, including {}).
        Identity (node_id/node_token), conda
        plumbing, and gateway URL are read-only from the UI — they
        need config.yaml + a node restart.

        The node validates each field before persisting to config.yaml
        and hot-restarts anything that needs restarting (file server on
        workspace_root change). On invalid input the node returns
        ``ok=False`` with a human-readable ``error``; this endpoint
        surfaces that as a 400 so the frontend can render it inline.
        """

        registry: NodeRegistry = app.state.registry
        session = registry.get_session(node_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"node {node_id!r} is not connected")

        patch = body.get("patch")
        if not isinstance(patch, dict) or not patch:
            raise HTTPException(status_code=400, detail="body must be {patch: {field: value, …}}")

        req_id = str(uuid.uuid4())
        resp = await _await_config_reply(
            app,
            session,
            "node_config_set_req",
            NodeConfigSetReq(req_id=req_id, patch=patch),
            req_id,
        )
        if not resp.get("ok", False):
            raise HTTPException(
                status_code=400,
                detail=resp.get("error") or "node rejected the config patch",
            )
        cfg = resp.get("config", {}) or {}
        _update_session_from_config(session, cfg)
        return {"node_id": node_id, "config": cfg}

    @app.get(
        "/api/artifacts",
        tags=["artifacts"],
        summary="Handle inventory with optional filesystem liveness check.",
    )
    async def list_artifacts(
        workflow_id: str | None = None,
        snapshot_id: str | None = None,
        job_id: str | None = None,
        node_id: str | None = None,
        state: str | None = None,
        check: int = 0,
        limit: int = 500,
        include_elements: bool = False,
    ) -> dict[str, Any]:
        """Rows for the Artifacts page.

        Scopes (mutually exclusive, checked in this order): ``job_id``,
        ``snapshot_id``, ``workflow_id``. Absent all three we return the
        latest ``limit`` handles across every workflow.

        ``check=1`` triggers one batched ``handle_check_req`` per
        producing node, so ``state`` returns real filesystem truth
        (alive/incomplete/dead) instead of the DB-derived
        ``deleted``/``pending`` split.
        """

        from hololab.gateway import artifacts as art

        book: HandleBook = app.state.handles
        registry: NodeRegistry = app.state.registry
        jobs_store: JobsStore = app.state.jobs_store

        if job_id is not None:
            handles = await book.list_by_job(job_id)
        elif snapshot_id is not None:
            handles = await book.list_by_snapshot(snapshot_id)
        elif workflow_id is not None:
            handles = await book.list_by_workflow(workflow_id)
        else:
            handles = await book.list_all()

        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        index = await ArtifactIndex.load(app.state.db)
        if not include_elements:
            handles = index.logical(handles)

        if node_id is not None:
            handles = [h for h in handles if h.node_id == node_id]

        job_ids = {h.job_id for h in handles if h.job_id}
        job_meta: dict[str, Any] = {}
        for jid in job_ids:
            j = await jobs_store.get(jid)
            if j is not None:
                job_meta[jid] = j

        drafts = await app.state.workflows.list_drafts()
        wf_names = {d["workflow_id"]: d["name"] for d in drafts}

        handles_by_node: dict[str, list[Any]] = {}
        for h in handles:
            handles_by_node.setdefault(h.node_id, []).append(h)

        live_map: dict[str, dict[str, Any]] = {}
        did_check = bool(check)
        if did_check:
            for nid, node_handles in handles_by_node.items():
                session = registry.get_session(nid)
                if session is None:
                    continue
                node_live = await art.check_handles_live(app, session, node_handles)
                live_map.update(node_live)

        rows: list[art.ArtifactRow] = []
        for h in handles:
            job = job_meta.get(h.job_id or "")
            wf_id = job.workflow_id if job else None
            node_session = registry.get_session(h.node_id)
            if did_check:
                st = art.state_from_check(live_map.get(h.handle_id), h)
            else:
                st = art.derived_state(h)
            rows.append(
                art.format_row(
                    h,
                    node_name=node_session.node_name if node_session else None,
                    workflow_id=wf_id,
                    workflow_name=wf_names.get(wf_id) if wf_id else None,
                    snapshot_id=job.snapshot_id if job else None,
                    algorithm_name=job.algorithm_name if job else None,
                    algorithm_version=job.algorithm_version if job else None,
                    state=st,
                    live_row=live_map.get(h.handle_id),
                )
            )

        if state is not None:
            rows = [r for r in rows if r.state == state]

        counts = art.rollup_states(rows)
        snapshot_ids_by_family: dict[str, set[str]] = {}
        for sid, jid in index.refs:
            family = index.family.get(jid)
            if family is not None:
                snapshot_ids_by_family.setdefault(family, set()).add(sid)
        public_rows = []
        protection_by_family = {}
        for row in rows[: max(0, int(limit))]:
            h = index.handles[row.handle_id]
            family = index.family.get(h.job_id)
            elements = [
                piece
                for piece in index.outputs.get(family, [])
                if piece.handle_id != h.handle_id
                and piece.output_port_name == h.output_port_name
                and index.canonical(piece).handle_id == h.handle_id
            ]
            sids = set(snapshot_ids_by_family.get(family, ()))
            if row.snapshot_id in index.snapshots:
                sids.add(row.snapshot_id)
            sids.update(sid for sid, hid in index.constant_refs if hid == h.handle_id)
            reason = None
            if family not in protection_by_family:
                protection_by_family[family] = index.deletion_protection(h)
            retained_families, retained_handles = protection_by_family[family]
            if h.job_id is not None and (family is None or family in index.uncertain):
                reason = "生产来源不完整 · 保守保留"
            elif family in retained_families or index.overlaps(h) & retained_handles:
                reason = "仍被运行记录或下游结果引用。请先删除引用它的运行记录"
            public_rows.append(
                {
                    **_artifact_row_to_json(row),
                    "snapshot_ids": sorted(sids),
                    "element_count": len(elements) if elements else None,
                    "partial": bool(h.job_id in index.jobs and index.jobs[h.job_id].parent_job_id),
                    "deletion_blocked_reason": reason,
                }
            )
        # ``size_bytes`` on the handle row was recorded at register time;
        # for user-cleaned rows we intentionally still count it toward
        # the historical total so run history doesn't look like it
        # produced nothing. Change to filter deleted if that turns out
        # to be more useful in practice.
        total_bytes = sum(
            h.size_bytes or 0
            for h in index.deletion_roots([index.handles[row.handle_id] for row in rows])
        )
        return {
            "rows": public_rows,
            "counts": counts,
            "total_bytes": total_bytes,
            "total_rows": len(rows),
            "checked": did_check,
        }

    @app.delete(
        "/api/artifacts/{handle_id}",
        tags=["artifacts"],
        summary="Delete one artifact from disk + mark the handle deleted.",
    )
    async def delete_one_artifact(handle_id: str) -> dict[str, Any]:
        from hololab.gateway import artifacts as art

        book: HandleBook = app.state.handles
        handle = await book.get(handle_id)
        if handle is None:
            raise HTTPException(status_code=404, detail="handle not found")
        resp = await art.delete_artifact(
            app, app.state.registry.get_session(handle.node_id), handle
        )
        return {**resp, "handle_id": handle_id, "state": "deleted"}

    @app.get(
        "/api/artifacts/summary",
        tags=["artifacts"],
        summary="Aggregate byte totals grouped by workflow.",
    )
    async def artifacts_summary() -> dict[str, Any]:
        book: HandleBook = app.state.handles
        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        index = await ArtifactIndex.load(app.state.db)
        rows = index.logical(await book.list_all(limit=None))
        by_workflow: dict[str, dict[str, Any]] = {}
        drafts = await app.state.workflows.list_drafts()
        wf_names = {d["workflow_id"]: d["name"] for d in drafts}
        # Job → workflow_id lookup, one SELECT per unique job_id.
        job_ids = {h.job_id for h in rows if h.job_id}
        wf_by_job: dict[str, str] = {}
        for jid in job_ids:
            j = await app.state.jobs_store.get(jid)
            if j is not None:
                wf_by_job[jid] = j.workflow_id
        for h in rows:
            wf = wf_by_job.get(h.job_id or "")
            if not wf:
                continue
            entry = by_workflow.setdefault(
                wf,
                {
                    "workflow_id": wf,
                    "workflow_name": wf_names.get(wf),
                    "total_bytes": 0,
                    "count": 0,
                    "deleted_count": 0,
                },
            )
            entry["count"] += 1
            entry["total_bytes"] += h.size_bytes or 0
            if h.deleted_ts is not None:
                entry["deleted_count"] += 1
        for wf, entry in by_workflow.items():
            entry["total_bytes"] = sum(
                h.size_bytes or 0
                for h in index.deletion_roots(
                    [h for h in rows if wf_by_job.get(h.job_id or "") == wf]
                )
            )
        return {
            "workflows": list(by_workflow.values()),
            "total_bytes": sum(w["total_bytes"] for w in by_workflow.values()),
            "total_count": sum(w["count"] for w in by_workflow.values()),
        }

    @app.post(
        "/api/artifacts/delete-bulk",
        tags=["artifacts"],
        summary="Delete every handle matching a filter (workflow / snapshot / only-dead).",
    )
    async def bulk_delete_artifacts(body: dict[str, Any]) -> dict[str, Any]:
        from hololab.gateway import artifacts as art

        book: HandleBook = app.state.handles
        registry: NodeRegistry = app.state.registry
        workflow_id = body.get("workflow_id")
        snapshot_id = body.get("snapshot_id")
        only_dead = bool(body.get("only_dead", False))
        if snapshot_id:
            handles = await book.list_by_snapshot(snapshot_id)
        elif workflow_id:
            handles = await book.list_by_workflow(workflow_id)
        else:
            raise HTTPException(status_code=400, detail="require one of workflow_id / snapshot_id")
        from hololab.gateway.artifact_lifecycle import ArtifactIndex

        index = await ArtifactIndex.load(app.state.db)
        handles = index.logical(handles)
        handles = [h for h in handles if h.deleted_ts is None]
        if only_dead:
            by_node: dict[str, list[Any]] = {}
            for h in handles:
                by_node.setdefault(h.node_id, []).append(h)
            live_map: dict[str, dict[str, Any]] = {}
            for nid, hs in by_node.items():
                s = registry.get_session(nid)
                if s is None:
                    continue
                live_map.update(await art.check_handles_live(app, s, hs))
            handles = [
                h for h in handles if art.state_from_check(live_map.get(h.handle_id), h) == "dead"
            ]
        results: list[dict[str, Any]] = []
        total_freed = 0
        for h in handles:
            session = registry.get_session(h.node_id)
            try:
                resp = await art.delete_artifact(app, session, h)
                total_freed += resp.get("freed_bytes") or 0
                results.append(
                    {
                        "handle_id": h.handle_id,
                        "state": "deleted",
                        "freed_bytes": resp.get("freed_bytes"),
                    }
                )
            except HTTPException as exc:
                results.append({"handle_id": h.handle_id, "state": "error", "error": exc.detail})
        return {
            "requested": len(handles),
            "results": results,
            "freed_bytes_total": total_freed,
        }

    @app.get("/api/packs", tags=["packs"], summary="All packs ever seen (persistent).")
    async def list_packs() -> list[dict[str, Any]]:
        registry: NodeRegistry = app.state.registry
        return await registry.load_persisted_packs_json()

    @app.get(
        "/api/handles/{handle_id}",
        response_model=HandleInfoOut,
        tags=["handles"],
        summary="Resolve a handle_id to its proxy URL + metadata.",
    )
    async def get_handle(handle_id: str) -> dict[str, Any]:
        """Look up one handle by id, returning its metadata + preview proxy URL.

        The frontend hits this after a workflow node reaches ``done`` to
        resolve the output_handle_id it received on the WS ``job_update``
        into a concrete URL it can stream from the preview drawer.

        The proxy sub-path is the handle's absolute path with the producer
        node's ``workspace_root`` stripped, so the URL is stable and
        self-contained even for handles that live several directories
        deep in the workspace.
        """

        book: HandleBook = app.state.handles
        registry: NodeRegistry = app.state.registry
        jobs_store: JobsStore = app.state.jobs_store

        handle = await book.get(handle_id)
        if handle is None:
            raise HTTPException(status_code=404, detail="handle not found")

        # Compute the preview URL: /proxy/{node_id}/{sub-path}.
        # ``strip_workspace_prefix`` tries the primary root then any legacy
        # roots (see NodeConfig.legacy_workspace_roots), so a handle
        # produced under an older workspace still resolves after a
        # workspace relocation. Falls back to the raw absolute path when
        # none of them match — the URL stays visible for diagnostics.
        session = registry.get_session(handle.node_id)
        sub = strip_workspace_prefix(session, handle.path)
        proxy_url = f"/proxy/{handle.node_id}/{sub.lstrip('/')}"

        # Resolve tags + preview + dims in one pass — the drawer needs all
        # three at open time so a generic port (``regroup.out``: raw
        # ``["any"]`` + no explicit ``preview:``) still lands on the right
        # viewer. See ``_resolve_handle_display_meta`` for the precedence
        # order and legacy-handle rationale.
        preview, dim_labels, dim_sizes, resolved_tags = await _resolve_handle_display_meta(
            handle, registry=registry, jobs_store=jobs_store, workflows=app.state.workflows
        )

        return {
            "handle_id": handle.handle_id,
            "node_id": handle.node_id,
            "storage": handle.storage,
            "tags": resolved_tags,
            "size_bytes": handle.size_bytes,
            "output_port_name": handle.output_port_name,
            "proxy_url": proxy_url,
            # Producing node's local absolute path — the Cobrowser
            # "Open in Cocoder" button feeds this to
            # ``window.flops.showDocument`` directly. See
            # docs/cobrowser-integration.md.
            "absolute_path": handle.path,
            # Tombstone timestamp — non-null means the artifact was
            # cleaned via DELETE /api/artifacts/{handle_id}. The preview
            # drawer keys off this to skip the <video>/<img> fetch and
            # render a "cleaned" placeholder instead of a broken frame.
            "deleted_ts": handle.deleted_ts,
            "preview": preview,
            "dim_labels": dim_labels,
            "dim_sizes": dim_sizes,
        }

    @app.get(
        "/api/handles/{handle_id}/summary",
        response_model=HandleSummary,
        tags=["handles"],
        summary="Server-parsed metadata for one handle (splatv/video/image/text/dir).",
    )
    async def get_handle_summary_endpoint(handle_id: str) -> dict[str, Any]:
        """Structured payload metadata — no bytes downloaded by the caller.

        Splatv: magic, gaussian count, texture dims, camera count.
        Video: container + size (duration needs ffprobe; not invoked here).
        Image: format + width/height for PNG/JPEG.
        Text: first ~20 lines + line count.
        Dir: entry listing (capped at 100 entries) + total size.
        """

        from hololab.gateway.handle_summary import summarize_handle

        book: HandleBook = app.state.handles
        registry: NodeRegistry = app.state.registry
        jobs_store: JobsStore = app.state.jobs_store
        handle = await book.get(handle_id)
        if handle is None:
            raise HTTPException(status_code=404, detail="handle not found")

        # Same strip semantics as /api/handles/{id} — primary root then
        # legacy roots so pre-relocation handles keep resolving.
        session = registry.get_session(handle.node_id)
        sub = strip_workspace_prefix(session, handle.path)
        proxy_url = f"/proxy/{handle.node_id}/{sub.lstrip('/')}"

        # Same shared resolution as ``get_handle`` — dim_labels drives the
        # summary walk depth; preview + resolved_tags ride along so the
        # summary response carries the same drawer hints as the info one.
        preview, dim_labels, dim_sizes, resolved_tags = await _resolve_handle_display_meta(
            handle,
            registry=registry,
            jobs_store=jobs_store,
            workflows=app.state.workflows,
            measure_dimensions=False,
        )
        depth = len(dim_labels) if dim_labels else None

        # Directory probing can enumerate thousands of entries.  It is pure
        # blocking filesystem work, so do it off the ASGI event loop; this
        # lets the frontend's bounded parallel metadata hydration actually
        # run in parallel instead of serialising eight requests here.
        # ``summarize_handle`` already measures dim_sizes, therefore the
        # display-meta call above intentionally does not perform the same
        # walk first.
        summary = await asyncio.to_thread(
            summarize_handle,
            replace(handle, tags=resolved_tags),
            depth=depth,
            dim_labels=dim_labels,
        )
        # summarize_handle also computes ``dim_sizes`` internally via the
        # same helper — prefer the summary's value (it saw the exact same
        # tree walk we asked for) and only fall back to the display-meta
        # copy when summary skipped the walk (e.g. file-storage handle).
        summary_dim_sizes = summary.get("dim_sizes")
        return {
            "handle_id": handle.handle_id,
            "kind": summary["kind"],
            "tags": resolved_tags,
            "storage": handle.storage,
            "size_bytes": handle.size_bytes,
            "proxy_url": proxy_url,
            "absolute_path": handle.path,
            "fields": summary.get("fields", {}),
            "element_count": summary.get("element_count"),
            "dim_sizes": summary_dim_sizes if summary_dim_sizes is not None else dim_sizes,
            "internal_count": summary.get("internal_count"),
            "internal_count_kind": summary.get("internal_count_kind"),
            "internal_count_items": summary.get("internal_count_items"),
            "runtime_shape": summary.get("runtime_shape"),
            "preview": preview,
            "dim_labels": dim_labels,
        }

    @app.get(
        "/api/pack-catalog",
        tags=["packs"],
        summary="Deduped pack catalog with port + param signatures.",
    )
    async def pack_catalog(key: str | None = None) -> Response:
        """Palette-shaped view: dedup by pack, include port/param signatures."""

        registry: NodeRegistry = app.state.registry
        if key is not None:
            from hololab.package_identity import canonical_name

            name, separator, version = key.rpartition("@")
            if not separator or not name or not version:
                raise HTTPException(422, "包引用必须包含名称和版本。")
            data = await _catalog_with_central(
                app, await registry.catalog_projection(keys={(canonical_name(name), version)})
            )
            raw = await asyncio.to_thread(_encode_json_bytes, data)
            return Response(content=raw, media_type="application/json")
        data = await _catalog_with_central(app, await registry.catalog_projection())
        raw = await asyncio.to_thread(_encode_json_bytes, data)
        return Response(content=raw, media_type="application/json")

    async def workflow_last_run(workflow_id: str) -> dict[str, Any] | None:
        """Latest snapshot and job rollup shared by Gallery and references."""
        from hololab.gateway.workflow_reads import last_runs

        return (await last_runs(app.state.db, [workflow_id])).get(workflow_id)

    @app.get(
        "/api/resolve",
        tags=["meta"],
        summary="Resolve a copy-pasted hololab:// reference to its resource + navigation links.",
    )
    async def resolve_ref(ref: str) -> dict[str, Any]:
        """Turn a ``hololab://<kind>/<id>`` token into a full resource + hop links.

        Powers the "user pasted a copy-of-something into chat, tell me
        what it is" agent flow. The UI's ⧉ copy buttons emit the tokens;
        this endpoint is how the agent turns them back into concrete
        resources without any guessing.

        Response shape::

            {
              "kind": "job" | "run" | "workflow" | "handle" | "pack" | "node",
              "ref": "hololab://job/…",
              "resource": { ...the full resource… },
              "related": {"snapshot": "/api/snapshots/…", "log": "/api/jobs/…/log", …}
            }

        ``related`` gives the agent 1-hop navigation links (as URL paths
        relative to this gateway) so it doesn't have to reason about
        endpoint shapes.
        """

        from hololab.gateway.refs import RefParseError, parse_ref

        try:
            parsed = parse_ref(ref)
        except RefParseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        workflows_store: WorkflowStore = app.state.workflows
        jobs_store: JobsStore = app.state.jobs_store
        book: HandleBook = app.state.handles
        registry: NodeRegistry = app.state.registry

        if parsed.kind == "library-resource":
            from hololab.gateway.library_distribution import resource_status

            resource = await resource_status(app.state.library, parsed.id)
            return {
                "kind": parsed.kind,
                "ref": parsed.canonical(),
                "resource": resource,
                "related": {
                    "resource": f"/api/library/resources/{parsed.id}",
                    "folder": f"/api/resolve?ref=hololab://library-folder/{resource['folder_id']}",
                    "page": f"/library?folder={resource['folder_id']}",
                },
            }

        if parsed.kind == "library-folder":
            folders = await app.state.library.rows(
                "SELECT * FROM library_folders WHERE folder_id=?", (parsed.id,)
            )
            if not folders:
                raise HTTPException(status_code=404, detail="Library folder not found")
            return {
                "kind": parsed.kind,
                "ref": parsed.canonical(),
                "resource": folders[0],
                "related": {
                    "resources": f"/api/library/resources?folder_id={parsed.id}",
                    "folders": "/api/library/folders",
                    "page": f"/library?folder={parsed.id}",
                },
            }

        if parsed.kind == "workflow":
            row = await workflows_store.get_draft(parsed.id)
            if row is None:
                raise HTTPException(status_code=404, detail="workflow not found")
            packs_by_key = packs_by_key_from_catalog(registry.catalog_json())
            from hololab.gateway.workflows import latest_runs_for_workflow

            latest_runs = await latest_runs_for_workflow(
                row.workflow_id,
                db=app.state.db,
                book=book,
                registry=registry,
                cache=app.state.summary_cache,
                graph=row.graph,
                packs_by_key=packs_by_key,
            )
            return {
                "kind": "workflow",
                "ref": parsed.canonical(),
                "resource": {
                    "workflow_id": row.workflow_id,
                    "name": row.name,
                    "last_run": await workflow_last_run(row.workflow_id),
                    "graph": agent_graph_dict(row.graph, packs_by_key, latest_runs=latest_runs),
                    "created_ts": row.created_ts,
                    "updated_ts": row.updated_ts,
                },
                "related": {
                    "workflow": f"/api/workflows/{row.workflow_id}",
                    "runs": f"/api/workflows/{row.workflow_id}/runs",
                    "run_pool": f"/api/workflows/{row.workflow_id}/runs?include_cases=true",
                    "cases": f"/api/workflows/{row.workflow_id}/cases",
                    "run": f"/api/workflows/{row.workflow_id}/run",  # POST to launch
                },
            }

        if parsed.kind == "run":
            snap = await workflows_store.get_snapshot(parsed.id)
            if snap is None:
                raise HTTPException(status_code=404, detail="snapshot not found")
            jobs = await jobs_store.list_by_snapshot(parsed.id)
            packs_by_key = packs_by_key_from_catalog(registry.catalog_json())
            from hololab.gateway.workflows import latest_runs_for_snapshot

            latest_runs = await latest_runs_for_snapshot(
                snap.snapshot_id,
                snap.graph,
                db=app.state.db,
                book=book,
                registry=registry,
                cache=app.state.summary_cache,
                packs_by_key=packs_by_key,
            )
            return {
                "kind": "run",
                "ref": parsed.canonical(),
                "resource": {
                    "snapshot_id": snap.snapshot_id,
                    "workflow_id": snap.workflow_id,
                    "created_ts": snap.created_ts,
                    "graph": agent_graph_dict(snap.graph, packs_by_key, latest_runs=latest_runs),
                    "jobs": jobs,
                },
                "related": {
                    "workflow": f"/api/workflows/{snap.workflow_id}",
                    "run_record": f"/api/snapshots/{snap.snapshot_id}",
                    "runs_list": f"/api/workflows/{snap.workflow_id}/runs",
                    "wait_for_done": (
                        f"/api/snapshots/{snap.snapshot_id}?wait_for_state=done&timeout=1800"
                    ),
                },
            }

        if parsed.kind == "job":
            job = await jobs_store.get(parsed.id)
            if job is None:
                raise HTTPException(status_code=404, detail="job not found")
            related: dict[str, str] = {
                "log": f"/api/jobs/{job.job_id}/log",
                "workflow": f"/api/workflows/{job.workflow_id}",
            }
            if job.snapshot_id:
                related["snapshot"] = f"/api/snapshots/{job.snapshot_id}"
            return {
                "kind": "job",
                "ref": parsed.canonical(),
                "resource": _job_to_json(
                    job, output_handles=await _output_handles_by_port(book, job.job_id)
                ),
                "related": related,
            }

        if parsed.kind == "handle":
            handle = await book.get(parsed.id)
            if handle is None:
                raise HTTPException(status_code=404, detail="handle not found")
            # Reuse the proxy_url logic from GET /api/handles/{id}.
            session = registry.get_session(handle.node_id)
            sub = strip_workspace_prefix(session, handle.path)
            proxy_url = f"/proxy/{handle.node_id}/{sub.lstrip('/')}"
            related_handle: dict[str, str] = {
                "summary": f"/api/handles/{handle.handle_id}/summary",
                "bytes": proxy_url,
            }
            if handle.job_id:
                related_handle["job"] = f"/api/jobs/{handle.job_id}"
            return {
                "kind": "handle",
                "ref": parsed.canonical(),
                "resource": {
                    "handle_id": handle.handle_id,
                    "node_id": handle.node_id,
                    "storage": handle.storage,
                    "tags": handle.tags,
                    "size_bytes": handle.size_bytes,
                    "output_port_name": handle.output_port_name,
                    "proxy_url": proxy_url,
                },
                "related": related_handle,
            }

        if parsed.kind == "pack":
            # ident is ``name@version``; find any catalog entry that matches.
            name, _, version = parsed.id.partition("@")
            match = next(
                (
                    entry
                    for entry in registry.catalog_json()
                    if same_package(entry["name"], entry["version"], name, version)
                ),
                None,
            )
            if match is None:
                raise HTTPException(status_code=404, detail="pack not found in current catalog")
            return {
                "kind": "pack",
                "ref": parsed.canonical(),
                "resource": match,
                "related": {"catalog": "/api/pack-catalog"},
            }

        if parsed.kind == "node":
            for row in await registry.as_summary_json():
                if row["node_id"] == parsed.id:
                    return {
                        "kind": "node",
                        "ref": parsed.canonical(),
                        "resource": row,
                        "related": {"nodes": "/api/nodes"},
                    }
            raise HTTPException(status_code=404, detail="node not online")

        if parsed.kind == "workflows":
            # Index-level ref: "this instance's workflow list". An agent
            # who receives this needs to know which workflows exist here
            # so it can pick one to drill into. We return the same shape
            # ``/api/workflows`` renders (used by the Gallery view), just
            # trimmed to the fields useful for triage — id, name,
            # node_count, and a last_run summary — so the payload is
            # small and self-describing.
            rows_full = await list_workflows()  # calls the local endpoint impl below
            summarized = [
                {
                    "workflow_id": w["workflow_id"],
                    "name": w["name"],
                    "node_count": w["node_count"],
                    "updated_ts": w["updated_ts"],
                    "last_run": w.get("last_run"),
                }
                for w in rows_full
            ]
            return {
                "kind": "workflows",
                "ref": parsed.canonical(),
                "resource": {
                    "workflow_count": len(summarized),
                    "workflows": summarized,
                },
                "related": {
                    "list": "/api/workflows",
                    "artifacts_index": "hololab://artifacts",
                },
            }

        if parsed.kind == "artifacts":
            # Index-level ref: "this instance's artifact inventory".
            # Delegate to the same handler that powers the Artifacts
            # page's summary panel (``/api/artifacts/summary``) — same
            # data, one place to keep truthful.
            summary = await artifacts_summary()
            return {
                "kind": "artifacts",
                "ref": parsed.canonical(),
                "resource": summary,
                "related": {
                    "summary": "/api/artifacts/summary",
                    "list": "/api/artifacts",
                    "workflows_index": "hololab://workflows",
                },
            }

        if parsed.kind == "graph-node":
            # A graph node reference is a POSITION in a workflow. It is
            # stable across runs — the position exists as long as the
            # workflow's draft graph mentions that graph_node_id. The
            # response enriches the position with (a) the current draft
            # values (algorithm, params, assignment, edges), and (b) the
            # freshest execution/output at this position via
            # snapshot_jobs, plus a ready-to-POST dispatch URL.
            from hololab.gateway.refs import split_graph_node_id

            workflow_id, graph_node_id = split_graph_node_id(parsed.id)
            with phase("draft"):
                draft = await workflows_store.get_draft(workflow_id)
            if draft is None:
                raise HTTPException(status_code=404, detail="workflow not found")
            gnode = next((n for n in draft.graph.nodes if n.id == graph_node_id), None)
            if gnode is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"graph node {graph_node_id!r} not in workflow "
                        f"{workflow_id!r}'s current draft"
                    ),
                )

            from hololab.constants import constant_value, is_constant, is_portal, is_portal_in
            from hololab.gateway.portals import (
                describe_portal_node,
                portal_outputs_for_input,
                portal_source_id,
            )

            if is_portal(gnode):
                portal_info = describe_portal_node(gnode, draft.graph)
                if is_portal_in(gnode):
                    p_upstream = [
                        {
                            "port": e.targetHandle,
                            "source_graph_node": e.source,
                            "source_port": e.sourceHandle,
                        }
                        for e in draft.graph.edges
                        if e.target == graph_node_id
                    ]
                    p_downstream = [
                        {
                            "target_graph_node": out_id,
                            "port": "portal",
                            "target_port": "out",
                        }
                        for out_id in portal_outputs_for_input(draft.graph, graph_node_id)
                    ]
                else:
                    src_pid = portal_source_id(gnode)
                    p_upstream = (
                        [
                            {
                                "port": "portal",
                                "source_graph_node": src_pid,
                                "source_port": "in",
                            }
                        ]
                        if src_pid
                        else []
                    )
                    p_downstream = [
                        {
                            "target_graph_node": e.target,
                            "port": e.sourceHandle,
                            "target_port": e.targetHandle,
                        }
                        for e in draft.graph.edges
                        if e.source == graph_node_id
                    ]
                return {
                    "kind": "graph-node",
                    "ref": parsed.canonical(),
                    "resource": {
                        "workflow_id": workflow_id,
                        "graph_node_id": graph_node_id,
                        "current_draft": gnode.model_dump(),
                        "portal": portal_info,
                        "latest_attribution": None,
                        "drift": False,
                        "upstream": p_upstream,
                        "downstream": p_downstream,
                    },
                    "related": {
                        "workflow": f"/api/workflows/{workflow_id}",
                    },
                }

            if is_constant(gnode):
                try:
                    digest, value = constant_value(gnode.operation, gnode.params)
                    constant = {"status": "ready", "digest": digest, "value": value}
                except ValueError as exc:
                    constant = {"status": "invalid", "error": str(exc)}
                return {
                    "kind": "graph-node",
                    "ref": parsed.canonical(),
                    "resource": {
                        "workflow_id": workflow_id,
                        "graph_node_id": graph_node_id,
                        "current_draft": gnode.model_dump(),
                        "constant": constant,
                        "latest_attribution": None,
                        "drift": False,
                        "upstream": [],
                        "downstream": [
                            {
                                "target_graph_node": e.target,
                                "port": e.sourceHandle,
                                "target_port": e.targetHandle,
                            }
                            for e in draft.graph.edges
                            if e.source == graph_node_id
                        ],
                    },
                }

            # Compute upstream / downstream edges as a self-describing
            # summary — agents can traverse without re-parsing the graph.
            upstream = [
                {
                    "port": e.targetHandle,
                    "source_graph_node": e.source,
                    "source_port": e.sourceHandle,
                }
                for e in draft.graph.edges
                if e.target == graph_node_id
            ]
            downstream = [
                {
                    "port": e.sourceHandle,
                    "target_graph_node": e.target,
                    "target_port": e.targetHandle,
                }
                for e in draft.graph.edges
                if e.source == graph_node_id
            ]

            # Find the freshest attribution at this graph_node_id across
            # all snapshots for this workflow. Ordering by snapshot
            # created_ts DESC then stopping at the first hit gives us
            # the "most recent artifact at this canvas slot" — matching
            # the same convention the frontend hydration uses.
            latest_job_id: str | None = None
            latest_snapshot_id: str | None = None
            latest_snapshot_created_ts: float | None = None

            with phase("attribution"):
                async with (
                    app.state.db.read() as conn,
                    conn.execute(
                        """
                        SELECT sj.job_id, sj.snapshot_id, s.created_ts
                        FROM snapshot_jobs sj
                        JOIN snapshots s ON s.snapshot_id = sj.snapshot_id
                        WHERE s.workflow_id = ? AND s.case_id IS NULL
                          AND sj.graph_node_id = ?
                        ORDER BY s.created_ts DESC
                        LIMIT 1
                        """,
                        (workflow_id, graph_node_id),
                    ) as cur,
                ):
                    row = await cur.fetchone()
                    if row is not None:
                        latest_job_id = row[0]
                        latest_snapshot_id = row[1]
                        latest_snapshot_created_ts = row[2]

            with phase("job"):
                latest_job = (
                    await jobs_store.get(latest_job_id) if latest_job_id is not None else None
                )
            with phase("handles"):
                latest_output_handles = (
                    await _output_handles_by_port(book, latest_job_id)
                    if latest_job_id is not None
                    else {}
                )

            resource: dict[str, Any] = {
                "workflow_id": workflow_id,
                "workflow_name": draft.name,
                "graph_node_id": graph_node_id,
                "algorithm_name": gnode.algorithm_name,
                "algorithm_version": gnode.algorithm_version,
                "params": dict(gnode.params),
                "assigned_node_id": gnode.assigned_node_id,
                "upstream": upstream,
                "downstream": downstream,
                "latest_snapshot_id": latest_snapshot_id,
                "latest_snapshot_created_ts": latest_snapshot_created_ts,
                "latest_job_id": latest_job_id,
                "latest_output_handles": latest_output_handles,
                # Keep draft configuration and historical execution separate:
                # they can legitimately differ after an unsaved/rerun edit.
                "current_draft": {
                    "algorithm_name": gnode.algorithm_name,
                    "algorithm_version": gnode.algorithm_version,
                    "params": dict(gnode.params),
                    "assigned_node_id": gnode.assigned_node_id,
                },
                "latest_attribution": (
                    {
                        "snapshot_id": latest_snapshot_id,
                        "snapshot_created_ts": latest_snapshot_created_ts,
                        "job_id": latest_job.job_id,
                        "state": latest_job.state.value,
                        "params": latest_job.params,
                        "output_handles": latest_output_handles,
                    }
                    if latest_job is not None
                    else None
                ),
                "drift": bool(latest_job is not None and dict(gnode.params) != latest_job.params),
            }

            # Additive contract: resolve the same draft types as workflow GET.
            from hololab.gateway.workflows import resolved_port_types

            draft_packs = packs_by_key_from_catalog(registry.catalog_json())
            draft_pack = draft_packs.get((gnode.algorithm_name, gnode.algorithm_version))
            if draft_pack is not None and latest_snapshot_id:
                from hololab.inline_values import effective_inline

                try:
                    current_values = {
                        p: item[0]
                        for p, item in effective_inline(gnode, draft.graph, draft_pack).items()
                    }
                    async with (
                        app.state.db.read() as conn,
                        conn.execute(
                            "SELECT input_port,digest FROM snapshot_input_values WHERE snapshot_id=? AND graph_node_id=?",
                            (latest_snapshot_id, gnode.id),
                        ) as cur,
                    ):
                        frozen_values = dict(await cur.fetchall())
                    resource["drift"] = resource["drift"] or current_values != frozen_values
                except ValueError:
                    resource["drift"] = True
            if draft_pack is not None:
                draft_types, _ = resolved_port_types(
                    gnode,
                    draft_pack,
                    draft.graph,
                    {n.id: n for n in draft.graph.nodes},
                    draft_packs,
                )
                resource["current_draft"]["port_types"] = draft_types.model_dump()

            related_gnode: dict[str, str] = {
                "workflow": f"/api/workflows/{workflow_id}",
                "dispatch": (
                    f"/api/workflows/{workflow_id}/dispatch/{graph_node_id}"
                ),  # POST — Continue or Fork onto the latest snapshot
            }
            if latest_snapshot_id is not None:
                related_gnode["latest_run"] = f"/api/snapshots/{latest_snapshot_id}"
            if latest_job_id is not None:
                related_gnode["latest_job"] = f"/api/jobs/{latest_job_id}"
                related_gnode["latest_job_log"] = f"/api/jobs/{latest_job_id}/log"

            return {
                "kind": "graph-node",
                "ref": parsed.canonical(),
                "resource": resource,
                "related": related_gnode,
            }

        # Unreachable — parse_ref would have rejected an unknown kind.
        raise HTTPException(status_code=500, detail=f"unhandled kind {parsed.kind!r}")

    # -- workflows -----------------------------------------------------------

    @app.get("/api/packs/registry", tags=["packs"])
    async def browse_packs(source: str, name: str | None = None):
        from hololab.gateway.pack_manager import browse, public_error

        try:
            return await asyncio.to_thread(browse, source, name)
        except Exception as exc:
            raise HTTPException(502, public_error(exc)) from exc

    @app.get("/api/packs/central-status", tags=["packs"])
    async def central_pack_status(keys: str, refresh: bool = False) -> dict[str, dict]:
        """Compare local offered content with configured registry mirrors.

        This is deliberately a best-effort observation: unavailable mirrors
        are represented in the result, never surfaced as an API failure.
        """
        requested = [key.strip() for key in keys.split(",") if key.strip()]
        if not requested or len(requested) > 250:
            raise HTTPException(
                422, "keys must contain 1-250 name@version values separated by commas."
            )
        from hololab.gateway.central_status import compare

        registry: NodeRegistry = app.state.registry
        sources = [
            source
            for session in registry.all_sessions()
            for source in getattr(session, "pack_sources", [])
        ]
        try:
            values = await asyncio.wait_for(
                asyncio.to_thread(
                    compare,
                    requested,
                    registry.catalog_json(),
                    sources,
                    app.state.central_status_cache,
                    refresh=refresh,
                ),
                timeout=CENTRAL_STATUS_DEADLINE_S,
            )
        except asyncio.TimeoutError:
            values = _central_unknown(requested, "registry comparison timed out")
        return app.state.central_status_cache.store_comparisons(requested, sources, values)

    @app.post("/api/packs/install", tags=["packs"])
    async def install_pack(body: dict[str, Any]):
        from hololab.gateway.pack_manager import http_source
        from hololab.package_identity import parse_spec
        from hololab.protocol.messages import PackInstallReq

        try:
            if (
                not isinstance(body.get("spec"), str)
                or not isinstance(body.get("source"), str)
                or not isinstance(body.get("node_id"), str)
            ):
                raise ValueError("invalid fields")
            parse_spec(body["spec"])
            source = http_source(body["source"])
            node_id = body["node_id"]
            request = PackInstallReq(
                req_id=str(uuid.uuid4()),
                spec=body["spec"],
                source=source,
                expected=body.get("expected"),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(
                422,
                {
                    "code": "invalid_request",
                    "message": "请选择计算节点、包版本和有效的注册表根地址。",
                },
            ) from exc
        session = app.state.registry.get_session(node_id)
        if session is None or not getattr(session, "pack_install_v1", False):
            raise HTTPException(
                409,
                {
                    "code": "node_unavailable",
                    "message": "计算节点离线或尚不支持页面安装，请更新节点后重试。",  # noqa: RUF001
                },
            )
        reply = await _await_node_reply(
            app,
            session,
            "pack_install_req",
            request,
            request.req_id,
            pending_key="pending_pack_installs",
            timeout_s=600,
        )
        result = reply["result"]
        if result.get("error"):
            raise HTTPException(409, result["error"])
        return result

    @app.get("/api/types", tags=["packs"])
    async def type_catalog():
        from hololab.type_registry import registry as types

        with types.read_batch():
            return {
                "generation": types.generation,
                "types": [d.declaration for d in types.definitions.values()],
            }

    @app.get("/api/types/{name}/assets/{asset:path}", tags=["packs"])
    async def type_asset(name: str, asset: str):
        from fastapi.responses import FileResponse

        from hololab.type_registry import registry as types

        definition = types.get(name)
        if definition is None:
            raise HTTPException(404, "type not found")
        root = definition.directory.resolve()
        target = (root / asset).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(404, "type asset not found")
        return FileResponse(target, headers={"Cache-Control": "no-store"})

    @app.post("/api/packs/reload", tags=["packs"])
    async def reload_packs(node_id: str | None = None):
        from hololab.protocol.messages import PackReloadReq

        registry = app.state.registry
        sessions = registry.all_sessions()
        if node_id is not None:
            session = registry.get_session(node_id)
            if session is None:
                raise HTTPException(404, "计算节点离线或不存在")
            sessions = [session]

        async def reload_one(session):
            request = PackReloadReq(req_id=str(uuid.uuid4()))
            try:
                reply = await _await_node_reply(
                    app,
                    session,
                    "pack_reload_req",
                    request,
                    request.req_id,
                    pending_key="pending_pack_reloads",
                    timeout_s=120,
                )
                sync_cfg = reply["result"].get("config_sync", {}).get("config")
                if isinstance(sync_cfg, dict):
                    _update_session_from_config(session, sync_cfg)
                return {"node_id": session.node_id, **reply["result"]}
            except HTTPException as exc:
                return {"node_id": session.node_id, "error": str(exc.detail)}

        return {"nodes": await asyncio.gather(*(reload_one(s) for s in sessions))}

    @app.get("/api/nodes/{node_id}/pack-status", tags=["packs"])
    async def pack_registry_status(node_id: str, name: str, version: str):
        from hololab.package_identity import validate_identity
        from hololab.protocol.messages import PackStatusReq

        try:
            validate_identity(name, version)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        session = app.state.registry.get_session(node_id)
        if session is None or not getattr(session, "registry_v1", False):
            raise HTTPException(409, "节点离线或尚不支持注册表状态查询")
        request = PackStatusReq(req_id=str(uuid.uuid4()), name=name, version=version)
        reply = await _await_node_reply(
            app,
            session,
            "pack_status_req",
            request,
            request.req_id,
            pending_key="pending_pack_status",
            timeout_s=120,
        )
        return reply["result"]

    @app.post("/api/capabilities/check", tags=["workflows"])
    async def capability_check(body: dict[str, Any]) -> dict[str, Any]:
        from hololab.gateway.capabilities import check_workflow

        try:
            from hololab.gateway.device_bindings import resolve_devices

            graph = WorkflowGraph.model_validate(body["graph"])
            fresh = bool(body.get("fresh", False))
            routing = await resolve_devices(
                app,
                graph,
                workflow_id=body.get("workflow_id"),
                strict=False,
                fresh=fresh,
            )
            reports = routing["reports"]
            unchecked = {node.id for node in graph.nodes} - reports.keys()
            return {
                "nodes": {
                    **reports,
                    **await check_workflow(app, graph, required=unchecked, fresh=fresh),
                }
            }
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    from hololab.gateway.submission import install_submission_guard

    install_submission_guard(app)
    from hololab.gateway.preview_work import PreviewWorkBudget

    app.add_middleware(PreviewWorkBudget)

    @app.post("/api/workflows/{workflow_id}/analyze", tags=["workflows"])
    async def analyze_workflow(workflow_id: str, body: dict[str, Any]) -> dict[str, Any]:
        from anyio import to_thread

        from hololab.gateway.preparation import analyze_execution, async_catalog_for_graph

        if await app.state.workflows.get_draft(workflow_id) is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        try:
            graph = await to_thread.run_sync(WorkflowGraph.model_validate, body["graph"])
            raw_case_id = body.get("case_id")
            if raw_case_id is not None and (
                not isinstance(raw_case_id, str) or not raw_case_id.strip()
            ):
                raise ValueError("case_id must be a non-empty string or null")
            case_id = raw_case_id.strip() if isinstance(raw_case_id, str) else None
            catalog = await async_catalog_for_graph(app.state.registry, graph)
            return await analyze_execution(
                app, workflow_id, graph, display_catalog=catalog, case_id=case_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/workflows/{workflow_id}/adopt-run", tags=["workflows"])
    async def adopt_workflow_run(workflow_id: str, body: AdoptRun, request: Request):
        require_operator(request)
        async with app.state.workflow_files.lock:
            return await adopt(app, workflow_id, body)

    @app.get("/api/workflows/{workflow_id}/canvas-state", tags=["workflows"])
    async def workflow_canvas_state(workflow_id: str) -> dict[str, Any]:
        """Current effective jobs + drift, without environment RPCs."""
        from hololab.gateway.canvas_jobs import canvas_state

        row = await app.state.workflows.get_legacy_draft(workflow_id)
        if row is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        return await canvas_state(app, workflow_id, row)

    @app.post("/api/handles/facts", tags=["handles"])
    async def handle_facts(body: dict[str, Any]) -> dict[str, Any]:
        from hololab.gateway.handle_facts import batch, persist

        ids = body.get("handle_ids", [])
        if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            raise HTTPException(422, detail="handle_ids must be a string list")
        ids = list(dict.fromkeys(ids))
        facts = await batch(app, ids)
        # Older completed jobs predate the completion-time facts hook.  A
        # first canvas visit must therefore enqueue their same background
        # probe, rather than leaving ``pending`` permanent or synchronously
        # walking their artifact trees on the first-paint request.
        pending = getattr(app.state, "handle_facts_pending", set())
        app.state.handle_facts_pending = pending
        tasks: set[asyncio.Task[None]] = getattr(app.state, "handle_facts_tasks", set())
        app.state.handle_facts_tasks = tasks
        book: HandleBook = app.state.handles
        registry: NodeRegistry = app.state.registry
        jobs_store: JobsStore = app.state.jobs_store
        limiter = getattr(app.state, "handle_facts_backfill_limiter", None)
        if limiter is None:
            limiter = app.state.handle_facts_backfill_limiter = asyncio.Semaphore(2)

        async def backfill(handle_id: str) -> None:
            try:
                async with limiter:
                    handle = await book.get(handle_id)
                    if handle is None:
                        return
                    _preview, labels, _sizes, _tags = await _resolve_handle_display_meta(
                        handle,
                        registry=registry,
                        jobs_store=jobs_store,
                        workflows=app.state.workflows,
                        measure_dimensions=False,
                    )
                    await persist(app, handle, labels)
            except Exception as exc:
                log.debug("artifact facts backfill failed", error_type=type(exc).__name__)
            finally:
                pending.discard(handle_id)

        for fact in facts:
            handle_id = fact["handle_id"]
            if fact["status"] != "pending" or handle_id in pending:
                continue
            pending.add(handle_id)
            task = asyncio.create_task(backfill(handle_id))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return {"facts": facts}

    @app.post("/api/workflows/{workflow_id}/prepare", tags=["workflows"])
    async def prepare_workflow(
        workflow_id: str, body: dict[str, Any], request: Request, response: Response
    ) -> dict[str, Any]:
        started = time.monotonic()
        from hololab.gateway.preparation import prepare_execution

        row = await app.state.workflows.get_legacy_draft(workflow_id)
        if row is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        draft_ready = time.monotonic()
        timing_id = browser_timing_id(app, request)
        from hololab.gateway.conditional import resolve_graph_routing

        graph = WorkflowGraph.model_validate(body["graph"]) if "graph" in body else row.graph
        routing = resolve_graph_routing(graph)
        required = (
            {body["node_id"]}
            if body.get("node_id")
            else {
                n.id
                for n in graph.nodes
                if n.kind not in ("view", "comment") and n.id in routing.active_nodes
            }
        )
        try:
            prepared = await prepare_execution(
                app,
                graph,
                required=required,
                strict=bool(body.get("node_id")),
                workflow_id=workflow_id,
                timing_id=timing_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        prepared_at = time.monotonic()
        from hololab.gateway.capabilities import environment_errors

        errors = environment_errors(prepared.execution["environment_checks"])
        errors.extend(
            issue["message"]
            for issue in prepared.execution["issues"]
            if not issue.get("node_id") or issue["node_id"] in required
        )
        token = str(uuid.uuid4())
        prepared_json = prepared.model_dump_json()
        queued_at = time.monotonic()

        async def write(conn):
            await conn.execute(
                "INSERT INTO execution_preparations VALUES (?, ?, ?, ?, ?)",
                (
                    token,
                    workflow_id,
                    prepared.execution["revision"],
                    prepared_json,
                    time.time(),
                ),
            )

        await app.state.db.write(write)
        committed_at = time.monotonic()
        compact = bool(body.get("node_id")) and (
            request.headers.get("X-HoloLab-Preparation-Response") == "dispatch"
        )
        result = {
            "token": token,
            "run_blockers": errors,
            "environment_checks": prepared.execution["environment_checks"],
            "revision": prepared.execution["revision"],
            "routing": prepared.execution.get("conditional_routing"),
        }
        if not compact:
            result.update(
                graph=prepared.model_dump(),
                environment_params=prepared.execution["environment_params"],
                sources=prepared.execution["sources"],
                issues=prepared.execution["issues"],
            )
        finished = time.monotonic()
        response.headers["Server-Timing"] = f"gateway;dur={(finished - started) * 1000:.1f}"
        if timing_id:
            log.info(
                "preparation HTTP profile",
                timing_id=timing_id,
                workflow_id=workflow_id,
                compact=compact,
                draft_s=round(draft_ready - started, 4),
                prepare_execution_s=round(prepared_at - draft_ready, 4),
                serialize_s=round(queued_at - prepared_at, 4),
                persist_s=round(committed_at - queued_at, 4),
                response_projection_s=round(finished - committed_at, 4),
                total_s=round(finished - started, 4),
            )
        return result

    @app.get("/api/workflows/{workflow_id}/viewer-view", tags=["workflows"])
    async def get_workflow_viewer_view(workflow_id: str) -> dict[str, Any]:
        store: WorkflowStore = app.state.workflows
        if await store.get_draft(workflow_id) is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        return {"workflow_id": workflow_id, "view": await store.get_viewer_view(workflow_id)}

    @app.put("/api/workflows/{workflow_id}/viewer-view", tags=["workflows"])
    async def put_workflow_viewer_view(workflow_id: str, body: dict[str, Any]) -> dict[str, Any]:
        view = body.get("view")
        if view is not None:
            if not isinstance(view, dict):
                raise HTTPException(status_code=400, detail="view must be an object or null")
            if view.get("v") not in (None, 2):
                raise HTTPException(status_code=400, detail="unsupported view version")
            for key in ("pos", "orbitTarget"):
                value = view.get(key)
                if value is not None and (
                    not isinstance(value, list)
                    or len(value) != 3
                    or not all(isinstance(v, int | float) for v in value)
                ):
                    raise HTTPException(status_code=400, detail=f"{key} must be a 3-number array")
        try:
            updated_ts = await app.state.workflows.put_viewer_view(workflow_id, view)
        except KeyError:
            raise HTTPException(status_code=404, detail="workflow not found") from None
        return {"workflow_id": workflow_id, "view": view, "updated_ts": updated_ts}

    @app.get(
        "/api/workflows",
        response_model=list[WorkflowSummaryOut],
        tags=["workflows"],
        summary="All workflows with node_count + last_run summary (Gallery + agent).",
    )
    async def list_workflows() -> list[dict[str, Any]]:
        """Gallery-shaped list of every workflow.

        Rows come out of ``list_drafts`` with ``node_count`` already
        computed; we then attach a ``last_run`` summary (most recent
        snapshot + its job state rollup) per workflow so the Gallery
        cards can render in one round-trip. Workflows with no runs get
        ``last_run: null`` so the card can show the empty-state pip
        instead of a wrong "done" colour.
        """

        workflows_store: WorkflowStore = app.state.workflows

        drafts = await workflows_store.list_drafts()

        from hololab.gateway.workflow_reads import last_runs

        indexed = {row["workflow_id"]: row for row in drafts}
        for wid, path, _mtime in await app.state.workflow_files.entries():
            try:
                row = await workflows_store.get_draft(wid)
            except (ValueError, OSError) as exc:
                log.warning(
                    "workflow list using last-known cache",
                    workflow_id=wid,
                    path=path,
                    error=str(exc),
                )
                row = await workflows_store._get_cached(wid)
            if row is not None:
                indexed[wid] = dict(
                    workflow_id=wid,
                    name=row.name,
                    node_count=len(row.graph.nodes),
                    created_ts=row.created_ts,
                    updated_ts=row.updated_ts,
                )
            if wid in indexed:
                indexed[wid].update(id=wid, path=path, missing=not Path(path).exists())
        drafts = list(indexed.values())
        for item in drafts:
            item.setdefault("id", item["workflow_id"])
        runs = await last_runs(app.state.db, [row["workflow_id"] for row in drafts])
        for row in drafts:
            row["last_run"] = runs.get(row["workflow_id"])
        return drafts

    @app.get("/api/packs/usage", tags=["packs"])
    async def pack_usage_overview():
        """Compact draft references for the local package index (no run graphs)."""
        try:
            return await app.state.pack_usage.get()
        except (ValueError, OSError) as exc:
            raise HTTPException(422, "工作流引用暂不可用, 请检查配方文件后重试。") from exc

    @app.get("/api/packs/{key:path}/usage", tags=["packs"])
    async def pack_usage(key: str):
        from hololab.package_identity import canonical_name

        name, separator, version = key.rpartition("@")
        if not separator or not name or not version:
            raise HTTPException(422, "包引用必须包含名称和版本。")
        try:
            return await app.state.pack_usage.get(f"{canonical_name(name)}@{version}")
        except (ValueError, OSError) as exc:
            raise HTTPException(422, "工作流引用暂不可用, 请检查配方文件后重试。") from exc

    @app.get("/api/workflows/{workflow_id}/recipe", tags=["workflows"])
    async def export_workflow_recipe(workflow_id: str):
        from fastapi.responses import Response

        from hololab.gateway.recipe_files import canonical, export_recipe

        row = await app.state.workflows.get_draft(workflow_id)
        if row is None:
            raise HTTPException(404, "workflow not found")
        document = export_recipe(row.graph, row.name, app.state.registry.catalog_json())
        return Response(
            canonical(document),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="recipe.json"'},
        )

    @app.post("/api/recipes/check", tags=["workflows"])
    async def check_recipe_dependencies(body: dict[str, Any]):
        from hololab.gateway.capabilities import check_workflow
        from hololab.gateway.recipe_files import diagnostics

        try:
            graph = WorkflowGraph.model_validate(body["graph"])
        except (ValueError, KeyError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "issues": diagnostics(graph, app.state.registry.catalog_json()),
            "environment": await check_workflow(app, graph),
        }

    @app.post("/api/recipes/import", tags=["workflows"])
    async def import_workflow_recipe(body: dict[str, Any]):
        from hololab.gateway.recipe_files import RecipeDocument, diagnostics, graph_from_document

        try:
            document = RecipeDocument.model_validate(body)
            graph = graph_from_document(document)
            row = await app.state.workflows.save_draft(
                workflow_id=None, name=document.name, graph=graph
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            "workflow_id": row.workflow_id,
            "issues": diagnostics(graph, app.state.registry.catalog_json()),
        }

    @app.post("/api/workflows/reload", tags=["workflows"])
    async def reload_workflow_files():
        return await app.state.workflow_files.scan()

    @app.get("/api/workflow-files/config", tags=["workflows"])
    async def workflow_files_config():
        return {"workflows_dir": str(app.state.workflow_files.root)}

    @app.post("/api/workflow-files", tags=["workflows"])
    async def create_workflow_file(body: dict[str, Any]):
        try:
            return await app.state.workflow_files.create(Path(body["parent_dir"]), body["name"])
        except (KeyError, ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/workflows/{workflow_id}/relink", tags=["workflows"])
    async def relink_workflow_file(workflow_id: str, body: dict[str, Any]):
        from hololab.gateway.workflow_files import read_document

        try:
            path = Path(body["path"]).resolve()
            document = read_document(path)
            if document.id != workflow_id:
                raise ValueError("workflow id mismatch")
            async with app.state.workflow_files.lock:
                await app.state.workflow_files.register(document, path)
            await app.state.workflow_files.scan()
            return {"id": workflow_id, "path": str(path)}
        except (KeyError, ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/workflows/{workflow_id}/move", tags=["workflows"])
    async def move_workflow_file(workflow_id: str, body: dict[str, Any]):
        """Move a workflow file and atomically retarget its registry entry."""
        try:
            if "parent_dir" not in body:
                raise ValueError("parent_dir is required")
            parent_dir = body["parent_dir"]
            if not isinstance(parent_dir, str):
                raise ValueError("parent_dir must be a string")
            name = body.get("name")
            if name is not None and not isinstance(name, str):
                raise ValueError("name must be a string when provided")
            moved = await app.state.workflow_files.move(workflow_id, Path(parent_dir), name)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(409, str(exc)) from exc
        except NotADirectoryError as exc:
            raise HTTPException(422, str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(409, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, f"permission denied while moving workflow: {exc}") from exc
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise HTTPException(409, str(exc)) from exc
            raise HTTPException(422, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

        files = app.state.workflow_files
        document = files.documents.get(workflow_id)
        if document is None:
            from hololab.gateway.workflow_files import read_document

            document = read_document(Path(moved["path"]))
            files.documents[workflow_id] = document
        if files.on_changed:
            await files.on_changed(workflow_id, document, moved["rev"])
        return moved

    @app.post("/api/workflow-files/open", tags=["workflows"])
    async def open_workflow_document(body: dict[str, Any]):
        from hololab.gateway.workflow_files import read_document

        files = app.state.workflow_files
        try:
            path = Path(body["path"]).expanduser().resolve()
            document = read_document(path)
            async with files.lock:
                for wid, existing, _ in await files.entries():
                    if wid == document.id and Path(existing) != path and Path(existing).exists():
                        raise HTTPException(
                            409, "duplicate workflow id; use relink or resolve the duplicate"
                        )
                    if wid != document.id and Path(existing) == path:
                        if body.get("replace_id") != wid:
                            raise HTTPException(
                                409,
                                {
                                    "code": "workflow_id_mismatch",
                                    "expected_id": wid,
                                    "id": document.id,
                                    "path": str(path),
                                },
                            )

                        async def unlink_registration(conn, wid=wid):
                            await conn.execute("DELETE FROM workflow_files WHERE id=?", (wid,))

                        await files.store._db.write(unlink_registration)
                await files.register(document, path)
            await files.scan()
            return {"id": document.id, "path": str(path)}
        except (KeyError, OSError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/workflow-files/import-recipe", tags=["workflows"])
    async def import_recipe_as_workflow_file(body: dict[str, Any]):
        from hololab.gateway.recipe_files import RecipeDocument, graph_from_document

        try:
            document = RecipeDocument.model_validate(body)
            files = app.state.workflow_files
            return await files.create(files.root, document.name, graph_from_document(document))
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/workflows/{workflow_id}/recreate", tags=["workflows"])
    async def recreate_workflow_document(workflow_id: str):
        from hololab.gateway.workflow_files import WorkflowDocument, write_document

        files = app.state.workflow_files
        async with files.lock:
            entry = next((r for r in await files.entries() if r[0] == workflow_id), None)
            if entry is None:
                raise HTTPException(404, "workflow path not registered")
            path = Path(entry[1])
            if path.exists():
                raise HTTPException(409, "path already exists; inspect its identity before opening")
            cached = await files.store._get_cached(workflow_id)
            document = WorkflowDocument(
                id=workflow_id, name=cached.name if cached else path.stem, graph=WorkflowGraph()
            )
            write_document(path, document)
            await files.register(document, path)
        await files.scan()
        return {"id": workflow_id, "path": str(path)}

    @app.get("/api/workflows/{workflow_id}/device-bindings", tags=["workflows"])
    async def get_device_bindings(workflow_id: str):
        if await app.state.workflows.get_draft(workflow_id) is None:
            raise HTTPException(404, "workflow not found")
        return await DeviceBindingStore(app.state.db).get(workflow_id)

    @app.patch("/api/workflows/{workflow_id}/device-bindings", tags=["workflows"])
    async def patch_device_bindings(workflow_id: str, body: DeviceBindingPatch):
        if await app.state.workflows.get_draft(workflow_id) is None:
            raise HTTPException(404, "workflow not found")
        try:
            return await DeviceBindingStore(app.state.db).patch(workflow_id, body)
        except DeviceBindingConflict as exc:
            raise HTTPException(
                409, {"code": "device_binding_conflict", "current": exc.current}
            ) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(404, "workflow not found") from exc

    @app.get("/api/workflows/{workflow_id}/artifact-roots", tags=["workflows"])
    async def get_workflow_artifact_roots(workflow_id: str):
        from hololab.gateway.artifact_roots import ArtifactRootStore

        if await app.state.workflows.get_draft(workflow_id) is None:
            raise HTTPException(404, "workflow not found")
        return await ArtifactRootStore(app.state.db).get(workflow_id)

    @app.patch("/api/workflows/{workflow_id}/artifact-roots", tags=["workflows"])
    async def patch_workflow_artifact_roots(workflow_id: str, body: dict[str, Any]):
        from pydantic import ValidationError

        from hololab.gateway.artifact_roots import (
            ArtifactRootConflict,
            ArtifactRootPatch,
            ArtifactRootStore,
        )
        from hololab.paths import artifact_roots_overlap, validate_artifact_root_path

        if await app.state.workflows.get_draft(workflow_id) is None:
            raise HTTPException(404, "workflow not found")
        try:
            patch_model = ArtifactRootPatch.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors()) from exc

        store_roots = ArtifactRootStore(app.state.db)
        try:
            current = await store_roots.get(workflow_id)
        except KeyError as exc:
            raise HTTPException(404, "workflow not found") from exc
        if current["revision"] != patch_model.base_revision:
            raise HTTPException(409, {"code": "artifact_root_conflict", "current": current})

        registry: NodeRegistry = app.state.registry
        normalized_roots: dict[str, str | None] = {}
        for node_id, raw_path in patch_model.roots.items():
            if not node_id.strip() or node_id != node_id.strip():
                raise HTTPException(
                    422, "node_id keys must be non-empty without surrounding whitespace"
                )
            if raw_path is None:
                normalized_roots[node_id] = None
                continue
            try:
                norm = validate_artifact_root_path(raw_path)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            session = registry.get_session(node_id)
            if session is None:
                raise HTTPException(
                    409,
                    f"compute node {node_id!r} is offline; bring it online to validate "
                    f"and authorize {norm!r}",
                )
            if not getattr(session, "job_workspace_root", False):
                raise HTTPException(
                    409,
                    f"compute node {node_id!r} does not support per-workflow artifact "
                    f"storage roots; upgrade the node first",
                )
            existing_roots = [
                r for r in (session.workspace_root, *(session.legacy_workspace_roots or [])) if r
            ]
            for existing in existing_roots:
                if artifact_roots_overlap(norm, existing):
                    raise HTTPException(
                        422,
                        f"artifact storage root {norm!r} overlaps existing node root {existing!r}",
                    )
            req_id = str(uuid.uuid4())
            resp = await _await_config_reply(
                app,
                session,
                "node_config_set_req",
                NodeConfigSetReq(req_id=req_id, patch={"register_artifact_root": norm}),
                req_id,
            )
            if not resp.get("ok", False):
                raise HTTPException(
                    400,
                    resp.get("error")
                    or f"compute node {node_id!r} rejected artifact root {norm!r}",
                )
            cfg = resp.get("config", {}) or {}
            _update_session_from_config(session, cfg)
            normalized_roots[node_id] = norm

        try:
            return await store_roots.patch(
                workflow_id,
                ArtifactRootPatch(base_revision=patch_model.base_revision, roots=normalized_roots),
            )
        except ArtifactRootConflict as exc:
            raise HTTPException(
                409, {"code": "artifact_root_conflict", "current": exc.current}
            ) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(404, "workflow not found") from exc

    @app.get("/api/workflows/{workflow_id}/content", tags=["workflows"])
    async def export_workflow_content(workflow_id: str):
        from fastapi.responses import Response

        from hololab.gateway.cases import case_rows
        from hololab.gateway.workflow_files import (
            CASE_TRANSFER_VERSION,
            WorkflowDocument,
            serialize,
        )

        row = await app.state.workflows.get_draft(workflow_id)
        if row is None:
            raise HTTPException(404, "workflow not found")
        async with app.state.db.read() as conn:
            cases = await case_rows(conn, workflow_id)
        current = await app.state.workflows.get_draft(workflow_id)
        if current != row or not cases:
            raise HTTPException(409, "Workflow changed during export. Retry with the latest draft.")
        graph = row.graph.model_copy(update={"variable_values": {}})
        document = WorkflowDocument.model_validate(
            {
                "formatVersion": CASE_TRANSFER_VERSION,
                "id": workflow_id,
                "name": row.name,
                "graph": graph,
                "cases": cases,
            }
        )
        return Response(
            serialize(document),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="export.workflow"'},
        )

    @app.put("/api/workflows/{workflow_id}/content", tags=["workflows"])
    async def put_workflow_content(workflow_id: str, body: dict[str, Any]):
        from hololab.gateway.workflow_files import WorkflowDocument, write_document

        files = app.state.workflow_files
        async with files.lock, files.store.case_write_lock:
            entry = next((r for r in await files.entries() if r[0] == workflow_id), None)
            if entry is None or not Path(entry[1]).exists():
                raise HTTPException(404, "workflow file missing")
            path = Path(entry[1])
            if "expected_mtime" not in body or "base_rev" not in body:
                raise HTTPException(428, "expected_mtime and base_rev required")
            if body.get("id", workflow_id) != workflow_id:
                raise HTTPException(409, "workflow id is immutable")
            if "formatVersion" in body and (
                type(body["formatVersion"]) is not int or body["formatVersion"] != 1
            ):
                raise HTTPException(422, "unsupported workflow formatVersion")
            if body["expected_mtime"] != path.stat().st_mtime:
                raise HTTPException(409, "workflow file changed")
            from hololab.gateway.workflow_files import read_document

            try:
                current = read_document(path)
            except (ValueError, OSError) as exc:
                raise HTTPException(422, str(exc)) from exc
            if current.id != workflow_id:
                raise HTTPException(409, "workflow file id changed")
            if type(body["base_rev"]) is not int or body["base_rev"] < 0:
                raise HTTPException(
                    422, "base_rev must be a nonnegative integer (reserved for Phase 2)"
                )
            if body["base_rev"] != files.revisions.get(workflow_id, 0):
                raise HTTPException(409, "workflow revision changed")
            try:
                from hololab.gateway.workflows import preserve_graph_extensions

                incoming = WorkflowDocument.model_validate(
                    {
                        key: value
                        for key, value in body.items()
                        if key not in ("expected_mtime", "base_rev")
                    }
                    | {"id": workflow_id}
                )
                if workflow_id in files._save_tasks:
                    current = files.documents.get(workflow_id) or current
                document = preserve_graph_extensions(current, incoming)
                if "variable_values" in incoming.graph.model_fields_set:
                    from hololab.gateway.legacy_case_input import plan_graph_values

                    async with files.store._db.read() as conn:
                        await plan_graph_values(conn, workflow_id, document.graph)
                task = files._save_tasks.pop(workflow_id, None)
                if task:
                    task.cancel()
                write_document(path, document)
                from hololab.gateway.workflow_files import serialize

                files.documents[workflow_id] = document
                files.disk_bytes[workflow_id] = serialize(document)
                files.revisions[workflow_id] = files.revisions.get(workflow_id, 0) + 1
                await files.register(document, path)
                await files.store._save_cached(
                    workflow_id=workflow_id,
                    name=document.name,
                    graph=document.graph,
                    legacy_values_write="variable_values" in incoming.graph.model_fields_set,
                )
            except (KeyError, ValueError, OSError) as exc:
                raise HTTPException(422, str(exc)) from exc
            if files.on_changed:
                await files.on_changed(workflow_id, document, files.revisions[workflow_id])
            return {
                "id": workflow_id,
                "path": str(path),
                "mtime": path.stat().st_mtime,
                "rev": files.revisions[workflow_id],
            }

    @app.get(
        "/api/workflows/{workflow_id}",
        response_model=WorkflowDetailOut,
        tags=["workflows"],
        summary="One workflow draft with agent-shaped graph (topological order + labels + topology_text).",
    )
    async def get_workflow(workflow_id: str, canvas: bool = False):
        files = app.state.workflow_files
        try:
            with phase("workflow_draft"):
                if canvas:
                    async with files.lock:
                        row = await app.state.workflows.get_legacy_draft(workflow_id)
                        metadata = await files.metadata(workflow_id) if row else {}
                else:
                    row = await app.state.workflows.get_legacy_draft(workflow_id)
        except (ValueError, OSError) as exc:
            raise HTTPException(422, f"配方文件无法打开: {exc}") from exc
        if row is None:
            raise HTTPException(status_code=404, detail="workflow not found")
        if canvas:
            # Use the original draft wire format, including opaque extensions.
            # The agent response model adds derived fields and drops extensions.
            with phase("workflow_canvas_encode"):
                return JSONResponse(
                    {
                        **metadata,
                        "workflow_id": row.workflow_id,
                        "name": row.name,
                        "graph": row.graph.model_dump(mode="json", exclude_none=True),
                        "created_ts": row.created_ts,
                        "updated_ts": row.updated_ts,
                    }
                )
        registry: NodeRegistry = app.state.registry
        # A canvas only needs manifests used by its own graph.  Fetching the
        # complete inventory is for the palette, which the frontend loads in
        # parallel and must not make this read scale with unrelated packs.
        graph_keys = {
            (node.algorithm_name, node.algorithm_version)
            for node in row.graph.nodes
            if node.kind == "algorithm" and node.algorithm_name and node.algorithm_version
        }
        with phase("workflow_pack_metadata"):
            packs_by_key = packs_by_key_from_catalog(registry.catalog_json(keys=graph_keys))
        from hololab.gateway.workflows import latest_runs_for_workflow

        with phase("workflow_history"):
            latest_runs = await latest_runs_for_workflow(
                workflow_id,
                db=app.state.db,
                book=app.state.handles,
                registry=registry,
                cache=app.state.summary_cache,
                graph=row.graph,
                packs_by_key=packs_by_key,
            )
        with phase("workflow_agent_graph"):
            graph = agent_graph_dict(row.graph, packs_by_key, latest_runs=latest_runs)
        return {
            # Full recipe diagnostics resolve every node separately.  The
            # canvas has no consumer for them, so keep them on explicit
            # validation/preparation paths rather than the first paint.
            "recipe_issues": [],
            **await app.state.workflow_files.metadata(workflow_id),
            "workflow_id": row.workflow_id,
            "name": row.name,
            "graph": graph,
            "created_ts": row.created_ts,
            "updated_ts": row.updated_ts,
        }

    @app.post("/api/workflows/{workflow_id}/reload", tags=["workflows"])
    async def reload_workflow_file(workflow_id: str, canvas: bool = False):
        return await get_workflow(workflow_id, canvas=canvas)

    @app.post(
        "/api/workflows",
        response_model=WorkflowSaveResult,
        tags=["workflows"],
        summary="Create or update a workflow draft.",
    )
    async def save_workflow(body: dict[str, Any]) -> dict[str, Any]:
        """Upsert a draft. Body: ``{workflow_id?, name, graph, base_updated_ts?, overwrite?, origin?}``.

        Concurrency contract (see docs/workflow-schema.md#optimistic-lock):

        * Mint (``workflow_id`` absent OR row does not yet exist): always
          200, ``base_updated_ts`` optional.
        * Update (``workflow_id`` names an existing row): **must** carry
          ``base_updated_ts`` — the ``updated_ts`` the caller last observed.
          - matches → 200, row is bumped.
          - mismatches → 409 with the current row so the caller can
            reconcile.
          - absent → 428 Precondition Required, current row attached.
            The old "no base_ts → warning + last-write-wins" leak that
            let stale-bundle Chrome tabs and unaware scripts clobber
            fresh edits is closed.
        * Escape hatch for trusted, intentional overwrites (e.g. the
          gateway's own restore-from-snapshot handler): send
          ``overwrite: true`` — the CAS is skipped but the broadcast
          still fires so live watchers re-hydrate.

        On success the gateway also emits a ``workflow_updated`` frame on
        the frontend WS so every open tab of this workflow can sync
        without polling. ``origin`` (opaque per-tab id) is echoed on the
        broadcast so the initiating tab ignores its own round-trip.
        """

        try:
            name = body["name"]
            graph_raw = body["graph"]
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=f"missing field: {exc}") from exc
        try:
            graph = WorkflowGraph.model_validate(graph_raw)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid graph: {exc}") from exc

        base_ts_raw = body.get("base_updated_ts")
        base_ts: float | None
        if base_ts_raw is None:
            base_ts = None
        elif isinstance(base_ts_raw, int | float):
            base_ts = float(base_ts_raw)
        else:
            raise HTTPException(
                status_code=400,
                detail="base_updated_ts must be a number if provided",
            )
        overwrite = bool(body.get("overwrite", False))
        origin_raw = body.get("origin")
        origin: str | None = None
        if origin_raw is not None:
            if not isinstance(origin_raw, str):
                raise HTTPException(
                    status_code=400,
                    detail="origin must be a string if provided",
                )
            origin = origin_raw

        try:
            row = await app.state.workflows.save_draft(
                workflow_id=body.get("workflow_id"),
                name=name,
                graph=graph,
                base_updated_ts=base_ts,
                require_base_updated_ts=not overwrite
                or app.state.workflows.file_authority is not None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except WorkflowConflict as conflict:
            current = conflict.current
            raise HTTPException(
                status_code=409,
                detail={
                    "file_changes": getattr(conflict, "file_changes", None),
                    "code": "workflow_conflict",
                    "message": (
                        "workflow was modified concurrently — reload the current "
                        "version before saving so your edits don't clobber the other "
                        "writer's changes"
                    ),
                    "base_updated_ts": conflict.base_updated_ts,
                    "current": {
                        "workflow_id": current.workflow_id,
                        "name": current.name,
                        "graph": current.graph.model_dump(mode="json"),
                        "created_ts": current.created_ts,
                        "updated_ts": current.updated_ts,
                    },
                },
            ) from conflict
        except WorkflowPreconditionRequired as pr:
            current = pr.current
            raise HTTPException(
                status_code=428,
                detail={
                    "code": "workflow_precondition_required",
                    "message": (
                        "workflow already exists and this save carried no "
                        "base_updated_ts — thread the last observed updated_ts "
                        "through to enable the concurrent-edit guard. "
                        "File authority does not allow unconditional overwrite."
                    ),
                    "current": {
                        "workflow_id": current.workflow_id,
                        "name": current.name,
                        "graph": current.graph.model_dump(mode="json"),
                        "created_ts": current.created_ts,
                        "updated_ts": current.updated_ts,
                    },
                },
            ) from pr

        # Layer-3: push the update to every subscribed frontend. Same
        # WS the canvas already uses for job/node events — no new socket,
        # no polling. ``origin`` echoes back so the initiating tab knows
        # to skip its own round-trip (the tab already ran the state
        # transition locally via ``onSaved``).
        hub: FrontendHub = app.state.hub
        hub.broadcast(
            encode(
                "workflow_updated",
                WorkflowUpdated(
                    workflow_id=row.workflow_id,
                    name=row.name,
                    updated_ts=row.updated_ts,
                    origin=origin,
                ),
            )
        )

        return {
            "workflow_id": row.workflow_id,
            "name": row.name,
            "updated_ts": row.updated_ts,
        }

    @app.delete(
        "/api/workflows/{workflow_id}",
        response_model=WorkflowDeleteResult,
        tags=["workflows"],
        summary="Permanently delete a workflow draft and its local workflow file.",
    )
    async def delete_workflow(workflow_id: str) -> dict[str, str]:
        files = app.state.workflow_files
        try:
            if await files.delete(workflow_id):
                return {"workflow_id": workflow_id, "state": "deleted"}
        except ValueError as exc:
            detail = str(exc)
            if detail.endswith("workflow file id changed"):
                raise HTTPException(409, detail) from exc
            raise HTTPException(422, detail) from exc
        await app.state.workflows.delete_draft(workflow_id)
        return {"workflow_id": workflow_id, "state": "deleted"}

    @app.post(
        "/api/workflows/{workflow_id}/run",
        tags=["runs"],
        summary=(
            "Snapshot the current draft and start execution — whole graph, "
            "one node (node_id), or from a node downward (from_node_id)."
        ),
    )
    async def run_workflow(workflow_id: str, request: Request) -> dict[str, Any]:
        """Trigger execution against the draft. Three modes on one endpoint.

        Body (all optional; empty body ⇒ whole-graph run):
          * ``node_id``: run just this one graph node (Continue-or-Fork on
            the workflow's latest snapshot; identical semantics to the
            "▶ Run this node" button and ``POST /api/workflows/{id}/dispatch/{node}``).
          * ``from_node_id``: rerun this node + everything downstream,
            reusing upstream outputs from the latest snapshot (identical
            to the "Rerun from here" button and
            ``POST /api/snapshots/{sid}/rerun-from/{node}``). Requires a
            prior snapshot to reuse from.
          * ``base_snapshot_id``: override the "latest snapshot" default
            for either single-node mode. Ignored on a whole-graph run.

        Returns immediately with the ids the executor will operate on.
        Job progress flows to subscribed frontends via the existing
        ``job_update`` broadcast, and long-poll ``GET /api/snapshots/{id}?
        wait_for_state=done`` on the returned snapshot to wait for
        completion.

        Response shape depends on ``mode``:
          * ``mode="graph"`` (default): ``{workflow_id, snapshot_id, node_count, mode}``
          * ``mode="node"``: ``{workflow_id, snapshot_id, job_id, operation, mode,
            parent_snapshot_id?, forked_at?}``
          * ``mode="from_node"``: ``{workflow_id, original_snapshot_id,
            new_snapshot_id, rerun_from_graph_node_id, rerun_graph_node_ids,
            reused_graph_node_ids, reused_job_ids, mode}``
        """

        try:
            body: dict[str, Any] = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=422, detail="request body must be a JSON object or empty"
            )

        node_id = body.get("node_id")
        from_node_id = body.get("from_node_id")
        base_snapshot_id = body.get("base_snapshot_id")

        if node_id is not None and from_node_id is not None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "specify at most one of `node_id` (run one node) or "
                    "`from_node_id` (rerun this node + downstream); got both"
                ),
            )

        # -- Single-node dispatch (Continue-or-Fork on latest snapshot). ------
        if node_id is not None:
            if not isinstance(node_id, str) or not node_id:
                raise HTTPException(status_code=422, detail="`node_id` must be a non-empty string")
            row = await app.state.workflows.get_legacy_draft(workflow_id)
            if row is None:
                raise HTTPException(status_code=404, detail="workflow not found")
            base = base_snapshot_id
            if base is None:
                snapshot_jobs_store: SnapshotJobsStore = app.state.snapshot_jobs
                base = await snapshot_jobs_store.get_latest_snapshot_for_workflow(workflow_id)
            try:
                result = await dispatch_graph_node(
                    app,
                    workflow_id=workflow_id,
                    graph=row.graph,
                    graph_node_id=node_id,
                    base_snapshot_id=base,
                )
            except DispatchError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"workflow_id": workflow_id, "mode": "node", **result}

        # -- From-node rerun (reuse upstream, re-execute this + downstream). --
        if from_node_id is not None:
            if not isinstance(from_node_id, str) or not from_node_id:
                raise HTTPException(
                    status_code=422, detail="`from_node_id` must be a non-empty string"
                )
            snapshot_jobs_store = app.state.snapshot_jobs
            base = base_snapshot_id or await snapshot_jobs_store.get_latest_snapshot_for_workflow(
                workflow_id
            )
            if base is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "cannot use `from_node_id` on a workflow with no prior "
                        "snapshot — run the whole workflow once first, or use "
                        "`node_id` instead (Continue on a fresh snapshot)"
                    ),
                )
            # Route through the tested rerun-from endpoint implementation.
            # rerun_from_node returns 404 for missing snapshot / node; those
            # bubble through because the helper raises HTTPException itself.
            result = await rerun_from_node(base, from_node_id)
            return {"workflow_id": workflow_id, "mode": "from_node", **result}

        # -- Whole-graph run (original behaviour). ----------------------------
        row = await app.state.workflows.get_legacy_draft(workflow_id)
        if row is None:
            raise HTTPException(status_code=404, detail="workflow not found")

        registry: NodeRegistry = app.state.registry

        execution_graph = row.graph

        try:
            validate_graph_identities(execution_graph)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        from hololab.gateway.preparation import submitted_execution, validate_prepared_graph
        from hololab.gateway.workflows import is_task_node

        prepared = (
            await submitted_execution(app, workflow_id, execution_graph)
            if any(is_task_node(n) for n in execution_graph.nodes)
            else execution_graph
        )
        validate_prepared_graph(registry, prepared)

        if not any(is_task_node(n) for n in execution_graph.nodes):
            return {
                "workflow_id": workflow_id,
                "snapshot_id": None,
                "node_count": 0,
                "mode": "constants",
                "message": "常量无需运行",
            }
        snapshot = await app.state.workflows.create_snapshot(
            workflow_id=workflow_id, graph=prepared
        )
        from hololab.gateway.canvas_jobs import materialize_current_results

        # A whole-graph run clears every task slot, so this is intentionally
        # an empty membership materialization.  Keeping the same call makes
        # all run creation paths share one definition of membership.
        await materialize_current_results(
            app,
            workflow_id,
            prepared,
            snapshot.snapshot_id,
            cleared={node.id for node in prepared.nodes},
            selected=[],
            include_outputs=False,
        )

        async def _run() -> None:
            try:
                await run_snapshot(
                    app,
                    snapshot_id=snapshot.snapshot_id,
                    graph=snapshot.graph,
                    workflow_id=workflow_id,
                )
            except (WorkflowRunError, ValueError) as exc:
                message = str(exc)

                async def record_error(conn):
                    await conn.execute(
                        "INSERT OR REPLACE INTO snapshot_preparation_errors VALUES (?, ?)",
                        (snapshot.snapshot_id, message),
                    )

                await app.state.db.write(record_error)
                log.warning("workflow run aborted", snapshot_id=snapshot.snapshot_id, error=message)

        # We deliberately don't await this — the REST call returns while the
        # DAG is still executing in the background; job_update broadcasts drive
        # the UI. The task is retained on app.state so the GC doesn't collect it.
        run_task = asyncio.create_task(_run(), name=f"hololab-run-{snapshot.snapshot_id}")
        _run_tasks = getattr(app.state, "workflow_run_tasks", set())
        _run_tasks.add(run_task)
        run_task.add_done_callback(_run_tasks.discard)
        app.state.workflow_run_tasks = _run_tasks

        from hololab.gateway.conditional import active_task_node_ids

        return {
            "workflow_id": workflow_id,
            "snapshot_id": snapshot.snapshot_id,
            "node_count": len(active_task_node_ids(snapshot.graph)),
            "view_node_count": sum(1 for n in snapshot.graph.nodes if n.kind == "view"),
            "mode": "graph",
        }

    @app.get(
        "/api/workflows/{workflow_id}/runs",
        response_model=list[RunSummary],
        tags=["runs"],
        summary="Every historical run of one workflow, newest first, with state rollup.",
    )
    async def list_workflow_runs(
        workflow_id: str,
        include_cases: bool = False,
        case_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Every historical run of one workflow, newest first.

        A "run" is one snapshot + all its jobs. We aggregate job states
        into a compact ``state_counts`` map (``done``/``failed``/``running``/
        …) so the frontend can render a one-glance status without a
        second round-trip per row. The full job list lives at
        ``/api/snapshots/{snapshot_id}``.
        """

        workflows_store: WorkflowStore = app.state.workflows
        handles: HandleBook = app.state.handles
        started = time.monotonic()

        # 404 rather than empty list on unknown workflow so the UI can
        # distinguish "no runs yet" from "no such workflow".
        draft = await workflows_store.get_draft(workflow_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="workflow not found")

        # A Runs row needs only summary columns.  Do not deserialize every
        # historical graph, hydrate every job JSON, or issue per-snapshot
        # queries: all three belonged to the snapshot-detail endpoint, not
        # this list.  ``members`` exactly mirrors JobsStore.list_by_snapshot:
        # lineage bridge rows plus non-done attempts created against the run.
        async def load_summaries() -> list[tuple[Any, ...]]:
            async with (
                app.state.db.read() as conn,
                conn.execute(
                    """
                WITH run_snapshots AS (
                  SELECT snapshot_id, workflow_id, created_ts,
                         favorite, note, case_id, parent_snapshot_id
                  FROM snapshots WHERE workflow_id=?
                  AND (? OR case_id IS NULL) AND (? IS NULL OR case_id=?)
                ), members AS (
                  SELECT s.snapshot_id, j.job_id, j.state
                  FROM run_snapshots s
                  JOIN snapshot_jobs sj ON sj.snapshot_id=s.snapshot_id
                  JOIN jobs j ON j.job_id=sj.job_id
                  UNION
                  SELECT s.snapshot_id, j.job_id, j.state
                  FROM run_snapshots s JOIN jobs j ON j.snapshot_id=s.snapshot_id
                  WHERE j.state != 'done'
                ), counts AS (
                  SELECT snapshot_id, state, count(*) AS count
                  FROM members GROUP BY snapshot_id, state
                )
                SELECT s.snapshot_id, s.workflow_id, s.created_ts,
                       s.favorite, s.note, e.message, c.state, c.count,
                       s.case_id,s.parent_snapshot_id,a.version_id,a.target_node_id,a.state
                FROM run_snapshots s
                LEFT JOIN snapshot_preparation_errors e ON e.snapshot_id=s.snapshot_id
                LEFT JOIN counts c ON c.snapshot_id=s.snapshot_id
                LEFT JOIN case_attempts a ON a.attempt_id = (
                  SELECT a2.attempt_id FROM case_attempts a2
                  WHERE a2.snapshot_id=s.snapshot_id
                  ORDER BY a2.created_ts DESC, a2.rowid DESC
                  LIMIT 1
                )
                ORDER BY s.created_ts DESC
                """,
                    (workflow_id, include_cases or case_id is not None, case_id, case_id),
                ) as cur,
            ):
                return await cur.fetchall()

        query_started = time.monotonic()
        artifacts_started = time.monotonic()
        rows, artifact_counts = await asyncio.gather(
            load_summaries(), handles.count_by_workflow_snapshots(workflow_id)
        )
        node_counts = workflows_store._snapshot_node_counts
        missing_counts = list({row[0] for row in rows if row[0] not in node_counts})
        if missing_counts:
            placeholders = ",".join("?" for _ in missing_counts)
            async with (
                app.state.db.read() as conn,
                conn.execute(
                    f"SELECT snapshot_id, COALESCE(json_array_length(graph_json, '$.nodes'), 0) "
                    f"FROM snapshots WHERE snapshot_id IN ({placeholders})",
                    missing_counts,
                ) as cur,
            ):
                if len(node_counts) + len(missing_counts) > 4096:
                    node_counts.clear()
                for sid, cnt in await cur.fetchall():
                    node_counts[sid] = cnt
        query_s = time.monotonic() - query_started

        summaries: dict[str, dict[str, Any]] = {}
        for row in rows:
            (
                snapshot_id,
                row_workflow_id,
                created_ts,
                favorite,
                note,
                error,
                state,
                count,
                run_case_id,
                parent_id,
                version_id,
                target_id,
                attempt_state,
            ) = row
            summary = summaries.setdefault(
                snapshot_id,
                {
                    "snapshot_id": snapshot_id,
                    "workflow_id": row_workflow_id,
                    "created_ts": created_ts,
                    "node_count": node_counts.get(snapshot_id, 0),
                    "favorite": bool(favorite),
                    "note": note,
                    "preparation_failure": error,
                    "case_id": run_case_id,
                    "parent_snapshot_id": parent_id,
                    "version_id": version_id,
                    "target_node_id": target_id,
                    "attempt_state": attempt_state,
                    "state_counts": {},
                },
            )
            if state is not None:
                summary["state_counts"][state] = count

        artifacts_s = time.monotonic() - artifacts_started
        out: list[dict[str, Any]] = []
        for summary in summaries.values():
            state_counts: dict[str, int] = summary["state_counts"]
            job_count = sum(state_counts.values())
            # A run is "done" iff every job in it is done; "failed" if any
            # is failed; else "running" (something's still moving) or
            # "pending" if nothing has moved yet. This mirrors the badge
            # colour heuristic the frontend already uses per-node.
            if not job_count:
                rollup = "pending"
            elif state_counts.get("failed", 0) > 0:
                rollup = "failed"
            elif state_counts.get("cancelled", 0) > 0 and state_counts.get("running", 0) == 0:
                rollup = "cancelled"
            elif state_counts.get("done", 0) == job_count:
                rollup = "done"
            elif state_counts.get("running", 0) or state_counts.get("assigned", 0):
                rollup = "running"
            else:
                rollup = "pending"
            if summary["preparation_failure"]:
                rollup = "failed"
            if summary["attempt_state"] is not None:
                rollup = summary["attempt_state"]
                if rollup == "done" and summary["target_node_id"] is not None:
                    rollup = "partial"
            out.append(
                {
                    "snapshot_id": summary["snapshot_id"],
                    "workflow_id": summary["workflow_id"],
                    "created_ts": summary["created_ts"],
                    "node_count": summary["node_count"],
                    "job_count": job_count,
                    "state_counts": state_counts,
                    "state": rollup,
                    "artifact_counts": artifact_counts.get(
                        summary["snapshot_id"], {"total": 0, "deleted": 0}
                    ),
                    "favorite": summary["favorite"],
                    "note": summary["note"],
                    **{
                        key: summary[key]
                        for key in (
                            "case_id",
                            "parent_snapshot_id",
                            "version_id",
                            "target_node_id",
                            "attempt_state",
                        )
                    },
                }
            )
        log.info(
            "runs list profile",
            workflow_id=workflow_id,
            run_count=len(out),
            summary_sql_s=round(query_s, 4),
            artifact_rollup_s=round(artifacts_s, 4),
            total_s=round(time.monotonic() - started, 4),
        )
        return out

    @app.patch(
        "/api/workflows/{workflow_id}/runs/{snapshot_id}",
        tags=["runs"],
        summary="Update user annotations (favorite flag, Markdown note) on a run.",
    )
    async def patch_run(
        workflow_id: str,
        snapshot_id: str,
        request: Request,
    ) -> dict[str, Any]:
        """Idempotent PATCH for per-run user annotations.

        Body fields are all optional:
          ``favorite`` (bool) — toggle starred / unstarred.
          ``note`` (str | null) — Markdown note; empty string or null clears it.

        Only fields present in the JSON body are written; absent fields are
        left unchanged. 404 when the run doesn't exist under this workflow.
        """

        workflows_store: WorkflowStore = app.state.workflows

        # Parse body manually so we can detect absent vs null fields.
        try:
            body: dict[str, Any] = await request.json()
        except Exception:
            body = {}

        favorite_val: bool | None = None
        note_val: str | None = None
        clear_note = False

        if "favorite" in body:
            raw = body["favorite"]
            if not isinstance(raw, bool):
                raise HTTPException(status_code=422, detail="'favorite' must be a boolean")
            favorite_val = raw

        if "note" in body:
            raw = body["note"]
            if raw is None or raw == "":
                clear_note = True
            elif isinstance(raw, str):
                note_val = raw
            else:
                raise HTTPException(status_code=422, detail="'note' must be a string or null")

        found = await workflows_store.patch_snapshot_annotations(
            snapshot_id,
            workflow_id,
            favorite=favorite_val,
            note=note_val,
            clear_note=clear_note,
        )
        if not found:
            raise HTTPException(status_code=404, detail="run not found")

        snap = await workflows_store.get_snapshot(snapshot_id)
        return {
            "snapshot_id": snapshot_id,
            "favorite": snap.favorite if snap else False,
            "note": snap.note if snap else None,
        }

    @app.get(
        "/api/snapshots/{snapshot_id}",
        response_model=SnapshotDetailOut,
        tags=["runs"],
        summary="One run's frozen graph + jobs; optional long-poll on ``?wait_for_state=``.",
    )
    async def get_snapshot(
        snapshot_id: str,
        wait_for_state: str | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """One run's full detail.

        Without ``wait_for_state`` this is a simple point-in-time read.

        With ``wait_for_state`` the server long-polls up to ``timeout``
        seconds (capped at 1800) waiting for the run's rollup to reach
        the requested state. Values:

        * ``done``   — every job terminal in state ``done``;
        * ``failed`` — at least one job in a failure state;
        * ``any``    — every job in some terminal state.

        Returns the current snapshot detail as soon as the condition is
        met, or the last observed detail with ``wait_timed_out=True`` if
        the timeout elapses. Designed for agent workflows: one call
        ``GET /api/snapshots/{id}?wait_for_state=done&timeout=1800``
        replaces a client-side polling loop.
        """

        store: JobsStore = app.state.jobs_store
        snap = await app.state.workflows.get_snapshot(snapshot_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="snapshot not found")

        _WAIT_CAP_SECONDS = 1800.0
        capped_timeout = max(0.0, min(timeout, _WAIT_CAP_SECONDS))

        # Total nodes in the frozen graph — required to distinguish
        # "one job done so far" from "the whole DAG is done", because
        # the executor dispatches jobs one at a time in topological
        # order (see execution.run_snapshot). Without this the wait
        # would return prematurely after the first node.
        from hololab.gateway.conditional import active_task_node_ids

        total_nodes = len(active_task_node_ids(snap.graph))

        def _matches(jobs: list[dict[str, Any]], target: str) -> bool:
            terminal = {"done", "failed", "cancelled", "orphaned"}
            if target == "done":
                # All nodes must have dispatched AND all must be done.
                return len(jobs) >= total_nodes and all(j["state"] == "done" for j in jobs)
            if target == "failed":
                # Any failure short-circuits the DAG, so the executor
                # will stop dispatching. Match as soon as ANY job is
                # failed — no need to wait for the full count.
                return any(j["state"] == "failed" for j in jobs)
            if target == "any":
                # "Any terminal state" means the run is over one way or
                # another — again, only meaningful once we've seen all
                # nodes OR at least one failure/cancel stopped the DAG.
                if any(j["state"] in ("failed", "cancelled") for j in jobs):
                    return True
                return len(jobs) >= total_nodes and all(j["state"] in terminal for j in jobs)
            raise HTTPException(
                status_code=400,
                detail=f"wait_for_state must be done|failed|any, got {target!r}",
            )

        waited = False
        wait_timed_out = False
        jobs = await store.list_by_snapshot(snapshot_id)
        if wait_for_state is not None:
            waited = True
            deadline = time.time() + capped_timeout
            poll_interval = 0.5
            while not _matches(jobs, wait_for_state):
                async with (
                    app.state.db.read() as conn,
                    conn.execute(
                        "SELECT 1 FROM snapshot_preparation_errors WHERE snapshot_id=?",
                        (snapshot_id,),
                    ) as cur,
                ):
                    if await cur.fetchone():
                        break
                if time.time() >= deadline:
                    wait_timed_out = True
                    break
                await asyncio.sleep(poll_interval)
                # Backoff up to 2s so a 20-min run doesn't hammer the DB.
                poll_interval = min(poll_interval * 1.5, 2.0)
                jobs = await store.list_by_snapshot(snapshot_id)

        registry: NodeRegistry = app.state.registry
        graph_keys = {
            (node.algorithm_name, node.algorithm_version)
            for node in snap.graph.nodes
            if node.kind == "algorithm" and node.algorithm_name and node.algorithm_version
        }
        packs_by_key = packs_by_key_from_catalog(await registry.catalog_projection(keys=graph_keys))
        from hololab.gateway.workflows import latest_runs_for_snapshot

        latest_runs = await latest_runs_for_snapshot(
            snapshot_id,
            snap.graph,
            db=app.state.db,
            book=app.state.handles,
            registry=registry,
            cache=app.state.summary_cache,
            packs_by_key=packs_by_key,
        )
        async with (
            app.state.db.read() as conn,
            conn.execute(
                "SELECT message FROM snapshot_preparation_errors WHERE snapshot_id=?",
                (snapshot_id,),
            ) as cur,
        ):
            error_row = await cur.fetchone()
        case_evidence = None
        if snap.case_id is not None:
            async with (
                app.state.db.read() as conn,
                conn.execute(
                    "SELECT attempt_id,version_id,batch_id,case_revision,mode,target_node_id "
                    "FROM case_attempts WHERE snapshot_id=? "
                    "ORDER BY created_ts DESC, rowid DESC LIMIT 1",
                    (snapshot_id,),
                ) as cur,
            ):
                if row := await cur.fetchone():
                    case_evidence = dict(
                        zip(
                            (
                                "attempt_id",
                                "version_id",
                                "batch_id",
                                "revision",
                                "mode",
                                "target_node_id",
                            ),
                            row,
                            strict=True,
                        )
                    )
            if case_evidence is not None:
                if case_evidence["target_node_id"] is not None:
                    case_evidence["mode"] = "manual"
                async with (
                    app.state.db.read() as conn,
                    conn.execute(
                        "SELECT graph_node_id,job_id,source_snapshot_id,source_version_id,"
                        "origin_snapshot_id,origin_version_id,witness_sha256 "
                        "FROM case_inherited_nodes WHERE snapshot_id=? ORDER BY graph_node_id",
                        (snapshot_id,),
                    ) as cur,
                ):
                    fields = (
                        "graph_node_id",
                        "job_id",
                        "source_snapshot_id",
                        "source_version_id",
                        "origin_snapshot_id",
                        "origin_version_id",
                        "witness_sha256",
                    )
                    case_evidence["inherited_nodes"] = [
                        dict(zip(fields, item, strict=True)) for item in await cur.fetchall()
                    ]
                pinned = (snap.graph.execution or {}).get("pinned_upstream_identities")
                if isinstance(pinned, dict) and pinned.get("nodes"):
                    case_evidence["pinned_upstream_identities"] = pinned
                canvas_sync = (snap.graph.execution or {}).get("canvas_sync")
                if isinstance(canvas_sync, dict) and isinstance(
                    canvas_sync.get("source_snapshots"), list
                ):
                    case_evidence["reanchor_sources"] = canvas_sync["source_snapshots"]
        from hololab.gateway.preparation import snapshot_code_evidence, snapshot_variable_evidence
        from hololab.publication_notes import notes_for

        def _build_snapshot_payload():
            return (
                snapshot_code_evidence(snap.graph),
                snapshot_variable_evidence(snap.graph),
                agent_graph_dict(snap.graph, packs_by_key, latest_runs=latest_runs),
            )

        published_as, (code_evidence, variable_evidence, graph_dict) = await asyncio.gather(
            notes_for(app.state.db, snapshot_id),
            asyncio.to_thread(_build_snapshot_payload),
        )
        return {
            "published_as": published_as,
            "result_adoption": (snap.graph.execution or {}).get("result_adoption"),
            "historical_input_reference": (snap.graph.execution or {}).get(
                "historical_input_reference"
            ),
            "code_evidence": code_evidence,
            "variable_evidence": variable_evidence,
            "conditional_routing": (snap.graph.execution or {}).get("conditional_routing"),
            "preparation_error": error_row[0] if error_row else None,
            "snapshot_id": snap.snapshot_id,
            "case_id": snap.case_id,
            "case_evidence": case_evidence,
            "parent_snapshot_id": snap.parent_snapshot_id,
            "workflow_id": snap.workflow_id,
            "created_ts": snap.created_ts,
            "snapshot_cosmetics_atomic": True,
            "graph": graph_dict,
            "jobs": jobs,
            "waited": waited,
            "wait_timed_out": wait_timed_out,
        }

    @app.post(
        "/api/workflows/{workflow_id}/restore-from-snapshot/{snapshot_id}",
        response_model=RestoreResult,
        tags=["runs"],
        summary="Overwrite the draft with a past run's frozen graph (clone params back).",
    )
    async def restore_from_snapshot(workflow_id: str, snapshot_id: str) -> dict[str, Any]:
        """Overwrite the draft with a past run's frozen graph.

        Effectively a "clone parameters back" affordance for the classic
        research loop: run → look at result → tweak one param → run
        again. Without this the user has to eyeball ``params_json`` from
        the jobs table and hand-edit the draft.

        The snapshot must belong to the same workflow — cross-workflow
        restore is rejected so you can't accidentally overwrite draft A
        with a run from draft B.
        """

        snap = await app.state.workflows.get_snapshot(snapshot_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="snapshot not found")
        if snap.case_id is not None:
            raise HTTPException(409, "Case snapshots cannot overwrite the shared draft")
        if snap.workflow_id != workflow_id:
            raise HTTPException(
                status_code=400,
                detail="snapshot belongs to a different workflow",
            )
        draft = await app.state.workflows.get_draft(workflow_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="workflow not found")

        # Intentional overwrite — the user explicitly asked to clone this
        # snapshot's params back onto the draft, so skip the base_ts CAS.
        row = await app.state.workflows.save_draft(
            workflow_id=workflow_id, name=draft.name, graph=snap.graph
        )
        # Layer-3: broadcast so any live tab picks up the freshly-restored
        # graph and re-hydrates its canvas without a manual reload.
        hub: FrontendHub = app.state.hub
        hub.broadcast(
            encode(
                "workflow_updated",
                WorkflowUpdated(
                    workflow_id=row.workflow_id,
                    name=row.name,
                    updated_ts=row.updated_ts,
                    origin=None,
                ),
            )
        )
        return {
            "workflow_id": row.workflow_id,
            "name": row.name,
            "restored_from_snapshot_id": snapshot_id,
            "updated_ts": row.updated_ts,
        }

    @app.get(
        "/api/snapshots/{snapshot_id}/deletion-preview",
        response_model=SnapshotDeletionPreview,
        tags=["runs"],
        summary=(
            "Ref-counted impact preview: how many artifacts a snapshot-delete "
            "would physically remove vs keep (still shared)."
        ),
    )
    async def snapshot_deletion_preview(snapshot_id: str) -> dict[str, Any]:
        from hololab.gateway.snapshot_delete import (
            compute_impact,
            impact_to_json,
            missing_artifacts,
        )

        impact = await compute_impact(app, snapshot_id)
        if impact is None:
            raise HTTPException(status_code=404, detail="snapshot not found")
        return impact_to_json(impact, await missing_artifacts(app, impact.physical_artifacts))

    @app.delete(
        "/api/snapshots/{snapshot_id}",
        response_model=SnapshotDeleteResult,
        tags=["runs"],
        summary=(
            "Delete a run: ref-counted physical delete of its exclusive "
            "artifacts (shared artifacts stay); orphaned jobs purged."
        ),
    )
    async def delete_snapshot_route(snapshot_id: str) -> dict[str, Any]:
        from hololab.gateway.snapshot_delete import delete_snapshot

        return await delete_snapshot(app, snapshot_id)

    @app.post(
        "/api/snapshots/{snapshot_id}/rerun-from/{graph_node_id}",
        tags=["runs"],
        summary="Re-run a snapshot starting from one node; upstream outputs are reused.",
    )
    async def rerun_from_node(snapshot_id: str, graph_node_id: str) -> dict[str, Any]:
        """Create a new snapshot that reuses upstream outputs from the given
        run and re-executes ``graph_node_id`` + everything downstream.

        Semantics:
          * ``to_rerun`` = {graph_node_id} plus its transitive downstream
            in the old snapshot's graph.
          * ``to_reuse`` = every other node in the graph. Each must have
            a ``done`` job in the old snapshot; the producer compute
            node must currently be online so the frontend can still
            stream that handle's bytes through ``/proxy``.
          * A new snapshot is created (same frozen graph, new
            snapshot_id). Reused nodes get done Job rows with
            ``reused_from_job_id`` set to the old job. Re-run nodes are
            dispatched normally in the background.

        Errors:
          * 404 — snapshot not found, or graph_node_id not in graph.
          * 400 — a to_reuse node has no done job in the old run.
          * 400 — the producer compute node for a reused output is offline.
        """

        registry: NodeRegistry = app.state.registry
        workflows_store: WorkflowStore = app.state.workflows

        old_snap = await workflows_store.get_snapshot(snapshot_id)
        if old_snap is None:
            raise HTTPException(status_code=404, detail="snapshot not found")

        if old_snap.case_id is not None:
            raise HTTPException(409, "Case snapshots only support full-graph execution")

        node_ids = {n.id for n in old_snap.graph.nodes}
        if graph_node_id not in node_ids:
            raise HTTPException(
                status_code=404,
                detail=f"graph node {graph_node_id!r} not in this snapshot's graph",
            )

        from hololab.constants import is_conditional, is_portal
        from hololab.gateway.conditional import (
            downstream_closures_within_branches,
            resolve_graph_routing,
        )

        old_routing = resolve_graph_routing(old_snap.graph, use_frozen=True)
        target_gnode = next(n for n in old_snap.graph.nodes if n.id == graph_node_id)
        if is_conditional(target_gnode):
            raise HTTPException(
                status_code=422,
                detail="IF 节点在调度前自动选路，无需单独运行",  # noqa: RUF001
            )
        if is_portal(target_gnode):
            raise HTTPException(
                status_code=422,
                detail="传送门节点仅负责透传连线，无需单独运行",  # noqa: RUF001
            )
        to_rerun = downstream_closures_within_branches(old_snap.graph, {graph_node_id}, old_routing)
        from hololab.gateway.workflows import is_task_node

        task_ids = {n.id for n in old_snap.graph.nodes if is_task_node(n)}
        if graph_node_id not in task_ids:
            raise HTTPException(status_code=422, detail="常量无需运行, 请运行消费节点")
        to_rerun &= task_ids
        online_node_ids = {s.node_id for s in registry.all_sessions()}

        # Confirm every to_rerun node is assigned to an online compute node
        # (validate_snapshot would catch this on a fresh /run, but we're
        # bypassing that path — do it explicitly).
        for gnode in old_snap.graph.nodes:
            if gnode.id not in to_rerun:
                continue
            if gnode.kind not in ("algorithm", "intrinsic"):
                continue
            if gnode.assigned_node_id is None or gnode.assigned_node_id not in online_node_ids:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"cannot re-run graph node {gnode.id!r}: assigned compute "
                        f"node {gnode.assigned_node_id!r} is not online"
                    ),
                )

        from hololab.gateway.preparation import (
            historical_execution,
            validate_frozen_rerun_parameters,
        )

        frozen = await historical_execution(app, old_snap)
        if (frozen.execution or {}).get("historical_input_reference"):
            raise HTTPException(
                409, "This legacy run has frozen historical inputs; prepare the current draft"
            )
        await validate_frozen_rerun_parameters(app, frozen, to_rerun)
        from hololab.gateway.canvas_jobs import canvas_jobs, materialize_current_results

        accepted_adoptions = {}
        selected = await canvas_jobs(
            app, old_snap.workflow_id, frozen, accepted_adoptions=accepted_adoptions
        )
        # This child is an execution plan. Only its retained producers may
        # inherit adoption; the source Run's authorization stays on that Run.
        frozen.execution.pop("result_adoption", None)
        frozen.execution.pop("continuation_evidence", None)
        frozen.execution.pop("inherited_adoptions", None)
        inherited = {
            nid: record for nid, record in accepted_adoptions.items() if nid not in to_rerun
        }
        if inherited:
            frozen.execution["inherited_adoptions"] = inherited
        new_snapshot = await workflows_store.create_snapshot(
            workflow_id=old_snap.workflow_id,
            graph=frozen,
            parent_snapshot_id=snapshot_id,
        )

        inherited_outputs = await materialize_current_results(
            app,
            old_snap.workflow_id,
            frozen,
            new_snapshot.snapshot_id,
            cleared=to_rerun,
            selected=selected,
        )

        async def _run() -> None:
            try:
                await run_snapshot(
                    app,
                    snapshot_id=new_snapshot.snapshot_id,
                    graph=frozen,
                    workflow_id=old_snap.workflow_id,
                    skip_graph_nodes=set(inherited_outputs),
                    seed_outputs=inherited_outputs,
                    include_inactive_nodes=to_rerun & old_routing.inactive_nodes,
                )
            except WorkflowRunError as exc:
                log.warning(
                    "rerun-from aborted", snapshot_id=new_snapshot.snapshot_id, error=str(exc)
                )

        run_task = asyncio.create_task(_run(), name=f"hololab-rerun-{new_snapshot.snapshot_id}")
        _run_tasks = getattr(app.state, "workflow_run_tasks", set())
        _run_tasks.add(run_task)
        run_task.add_done_callback(_run_tasks.discard)
        app.state.workflow_run_tasks = _run_tasks

        return {
            "workflow_id": old_snap.workflow_id,
            "original_snapshot_id": snapshot_id,
            "new_snapshot_id": new_snapshot.snapshot_id,
            "rerun_from_graph_node_id": graph_node_id,
            "rerun_graph_node_ids": sorted(to_rerun),
            "reused_graph_node_ids": sorted(inherited_outputs),
            "reused_job_ids": [
                next(
                    job["job_id"]
                    for job in await app.state.jobs_store.list_by_snapshot(new_snapshot.snapshot_id)
                    if job.get("graph_node_id") == gid and job.get("parent_job_id") is None
                )
                for gid in sorted(inherited_outputs)
            ],
        }

    @app.post(
        "/api/workflows/{workflow_id}/dispatch/{graph_node_id}",
        tags=["runs"],
        summary=(
            "Continue-or-Fork dispatch of a single graph node onto the "
            "workflow's most recent snapshot (V8 model)."
        ),
    )
    async def dispatch_single_node(
        request: Request,
        workflow_id: str,
        graph_node_id: str,
        base_snapshot_id: str | None = None,
    ) -> JSONResponse:
        """Dispatch one graph node (Continue or Fork on a base snapshot).

        Semantics (see ``docs/workflow-schema.md#lineage-snapshots``):
          * Continue — the target graph node has NO produced artifact in
            the base snapshot yet. The new job is attributed to the base
            snapshot; snapshot_id doesn't change. Every upstream input
            must already be produced in the base snapshot (the caller
            has to run upstream first).
          * Fork — the target graph node already has a produced artifact
            in the base snapshot. A new snapshot is created with the
            base as ``parent_snapshot_id``; every parent-snapshot
            attribution at nodes NOT downstream of the fork point is
            inherited into the new snapshot; the new job runs at the
            fork point.
          * If ``base_snapshot_id`` is None the caller wants a fresh
            snapshot — Continue on empty; the workflow's history gets
            one new head.

        Response shape::

            {
              "snapshot_id":        "<target snapshot>",
              "job_id":             "<newly dispatched job>",
              "operation":          "continue" | "fork",
              "parent_snapshot_id": "<only when operation='fork'>",
              "forked_at":          "<only when operation='fork'>"
            }

        Errors:
          * 404 — workflow not found; graph node not in the current draft.
          * 400 — upstream inputs not resolvable in the base snapshot
            (dispatch upstream first); assigned compute node offline.
        """

        received_at = time.monotonic()
        workflows_store: WorkflowStore = app.state.workflows
        row = await workflows_store.get_legacy_draft(workflow_id)
        if row is None:
            raise HTTPException(status_code=404, detail="workflow not found")

        # If the caller didn't name a base, default to the workflow's
        # most recent snapshot (Continue/Fork extends the head). None
        # is fine — it just means "start a fresh snapshot".
        if base_snapshot_id is None:
            snapshot_jobs_store: SnapshotJobsStore = app.state.snapshot_jobs
            base_snapshot_id = await snapshot_jobs_store.get_latest_snapshot_for_workflow(
                workflow_id
            )

        try:
            result = await dispatch_graph_node(
                app,
                workflow_id=workflow_id,
                graph=row.graph,
                graph_node_id=graph_node_id,
                base_snapshot_id=base_snapshot_id,
            )
        except DispatchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        queue_job_link(app, request, result["job_id"])

        # Expose the gateway portion directly in Chromium's Network timing
        # view.  It makes a long client request distinguishable from time
        # spent before the request reached this ASGI handler (browser socket
        # queueing / event-loop admission).
        return JSONResponse(
            result,
            headers={"Server-Timing": f"gateway;dur={(time.monotonic() - received_at) * 1000:.1f}"},
        )

    # -- cosmetic patch endpoints ---------------------------------------------
    #
    # ``preview_open`` and ``position`` are cosmetic — they don't
    # participate in dispatch, so mutating them doesn't Fork a
    # snapshot. Two endpoints, one for each editable graph_json:
    #
    #   * Draft edit → also mirrored onto the workflow's most recent
    #     snapshot so the "back to last run" hydration stays in sync.
    #   * Snapshot edit → only that snapshot is touched.
    #
    # The server enforces the cosmetic allowlist regardless of what the
    # body contains — a client that tries to smuggle a ``params`` edit
    # through the cosmetic endpoint gets 400.

    _COSMETIC_FIELDS: set[str] = {"preview_open", "position", "comment"}

    def _validate_cosmetic_patch(patch: dict[str, Any]) -> dict[str, Any]:
        """Return the subset of ``patch`` in the cosmetic allowlist.

        Rejects (400) if any field outside the allowlist is present.
        Empty patches are also rejected — a no-op call is a bug on the
        caller's side, not a legal request.
        """

        stray = set(patch.keys()) - _COSMETIC_FIELDS
        if stray:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"cosmetic patch may only touch {sorted(_COSMETIC_FIELDS)}; "
                    f"non-cosmetic fields present: {sorted(stray)}"
                ),
            )
        if not patch:
            raise HTTPException(status_code=400, detail="cosmetic patch is empty")
        validated = dict(patch)
        if "comment" in validated:
            comment = validated["comment"]
            if comment is not None and not isinstance(comment, str):
                raise HTTPException(
                    status_code=400,
                    detail="cosmetic field 'comment' must be a string or null",
                )
            if isinstance(comment, str) and not comment.strip():
                validated["comment"] = None
        return validated

    def _apply_cosmetic_to_graph_json(
        graph_json: str, graph_node_id: str, patch: dict[str, Any]
    ) -> str:
        """Patch one graph node's cosmetic fields inside a stored JSON blob.

        We parse → mutate → re-serialise rather than round-tripping
        through :class:`WorkflowGraph` because the stored blob may
        legitimately contain historical fields the current schema no
        longer knows about (or vice versa — new field on old row).
        Direct JSON manipulation is the only way to keep unrelated
        fields intact across schema evolution.
        """

        data = json.loads(graph_json)
        nodes = data.get("nodes", [])
        target = None
        for n in nodes:
            if n.get("id") == graph_node_id:
                target = n
                break
        if target is None:
            raise HTTPException(
                status_code=404,
                detail=f"graph node {graph_node_id!r} not found in graph",
            )
        for key, value in patch.items():
            if key in ("preview_open", "comment") and value is None:
                target.pop(key, None)
            else:
                target[key] = value
        return json.dumps(data)

    async def _write_snapshot_cosmetic(
        snapshot_id: str, graph_node_id: str, patch: dict[str, Any]
    ) -> None:
        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(
                "SELECT graph_json FROM snapshots WHERE snapshot_id=?", (snapshot_id,)
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                raise HTTPException(404, "snapshot not found")
            graph_json = _apply_cosmetic_to_graph_json(row[0], graph_node_id, patch)
            await conn.execute(
                "UPDATE snapshots SET graph_json=? WHERE snapshot_id=?", (graph_json, snapshot_id)
            )

        await app.state.db.write(write)

    @app.patch(
        "/api/workflows/{workflow_id}/graph-nodes/{graph_node_id}/cosmetic",
        tags=["workflows"],
        summary=("Update cosmetic fields (preview_open / position / comment) on one graph node."),
    )
    async def patch_workflow_graph_node_cosmetic(
        workflow_id: str,
        graph_node_id: str,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        """Update a graph node's cosmetic fields on the draft AND mirror
        the change to the workflow's most recent snapshot.

        The "current corresponding snapshot" from the V8 model — the one
        the draft view hydrates state badges + preview carets from — is
        the workflow's newest snapshot. Mirroring cosmetic edits there
        means the "switch to the last run view" experience carries the
        drawer state over instead of resetting it, which is what the
        cosmetic-vs-structural boundary is *for*.

        Response includes both the draft's post-patch node view and
        whether the latest snapshot was mirrored (``mirrored_to``:
        snapshot_id or ``null`` when the workflow has no runs yet).
        """

        validated = _validate_cosmetic_patch(patch)
        workflows_store: WorkflowStore = app.state.workflows

        current = await workflows_store.get_draft(workflow_id)
        if current is None:
            raise HTTPException(404, "workflow not found")

        # Cosmetics belong to the local overlay, not the authoritative recipe.
        # Patch the latest cache in the writer transaction without advancing its
        # semantic revision or rewriting a file on a preview-caret click.
        async def write_cosmetic(conn):
            row = await (
                await conn.execute(
                    "SELECT draft_json FROM workflows WHERE workflow_id=?", (workflow_id,)
                )
            ).fetchone()
            if row is None:
                raise HTTPException(404, "workflow not found")
            patched = _apply_cosmetic_to_graph_json(row[0], graph_node_id, validated)
            await conn.execute(
                "UPDATE workflows SET draft_json=? WHERE workflow_id=?", (patched, workflow_id)
            )

        await app.state.db.write(write_cosmetic)

        # Mirror to the latest snapshot (if the workflow has any).
        snapshots = await workflows_store.list_snapshots_for_workflow(workflow_id)
        mirrored_to: str | None = None
        if snapshots:
            latest_snapshot = snapshots[0]
            try:
                await _write_snapshot_cosmetic(
                    latest_snapshot.snapshot_id, graph_node_id, validated
                )
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                # A node added after the run has no matching snapshot slot.
            else:
                mirrored_to = latest_snapshot.snapshot_id

        return {
            "workflow_id": workflow_id,
            "graph_node_id": graph_node_id,
            "applied": validated,
            "mirrored_to": mirrored_to,
        }

    @app.patch(
        "/api/snapshots/{snapshot_id}/graph-nodes/{graph_node_id}/cosmetic",
        tags=["runs"],
        summary=(
            "Update cosmetic fields on one snapshot's graph node (structural "
            "fields remain immutable)."
        ),
    )
    async def patch_snapshot_graph_node_cosmetic(
        snapshot_id: str,
        graph_node_id: str,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        """Update a snapshot's own graph_json for cosmetic fields.

        Historical snapshots each carry their own cosmetic state — the
        drawer users had open then vs. now can legitimately differ.
        This endpoint lets the read-only snapshot canvas persist a
        drawer toggle without propagating elsewhere.
        """

        validated = _validate_cosmetic_patch(patch)

        await _write_snapshot_cosmetic(snapshot_id, graph_node_id, validated)

        return {
            "snapshot_id": snapshot_id,
            "graph_node_id": graph_node_id,
            "applied": validated,
        }

    @app.get(
        "/api/artifacts/{handle_id}/lineage",
        tags=["artifacts"],
        summary=(
            "Provenance DAG for one artifact — walks ancestors and descendants "
            "through jobs.input_handles."
        ),
    )
    async def get_artifact_lineage(
        handle_id: str,
        direction: str = "both",
        max_depth: int = 20,
    ) -> dict[str, Any]:
        """Return the provenance sub-DAG of one artifact.

        Blood lineage is derivable from what we already store: each
        artifact carries a ``job_id`` (its producer); each job carries
        an ``input_handles`` map (its consumed artifacts). Walking this
        pair gives us the full ancestor / descendant graph without
        introducing a redundant column. See docs about the artifact
        provenance graph — same shape as the workflow canvas, one node
        per artifact.

        Args:
            handle_id: the artifact to root the lineage at.
            direction: ``"up"`` (ancestors only), ``"down"`` (descendants
                only), ``"both"`` (default).
            max_depth: bounded BFS to prevent traversing degenerate
                DAGs. Clamp between 1 and 200.

        Response shape::

            {
              "root":     "<handle_id>",
              "nodes":    [{artifact_id, producing_job_id, algorithm,
                             version, params, node_id, storage,
                             created_ts}],
              "edges":    [{parent: artifact_id, child: artifact_id,
                             consuming_port_name, consuming_job_id}]
            }
        """

        if direction not in ("up", "down", "both"):
            raise HTTPException(status_code=400, detail="direction must be up|down|both")
        max_depth = max(1, min(max_depth, 200))

        from hololab.gateway.artifact_lifecycle import artifact_lineage

        return await artifact_lineage(app.state.db, handle_id, direction, max_depth)

    @app.get(
        "/api/jobs",
        response_model=list[JobRow],
        tags=["jobs"],
        summary="Recent jobs; filter by workflow / case / state / algorithm.",
    )
    async def list_jobs(
        workflow_id: str | None = None,
        case_id: str | None = None,
        state: str | None = None,
        algorithm_name: str | None = None,
        limit: int = 200,
        order: str = "desc",
        include_cases: bool = True,
    ) -> list[dict[str, Any]]:
        """Filters (all optional) AND-compose. ``order=asc|desc`` (default
        desc = newest first, matching the panel + Gallery).

        ``case_id`` scopes to jobs attributed to that Case (via originating
        snapshot, fan-out parent, or ``snapshot_jobs`` lineage) and implicitly
        includes Case jobs. Legacy unscoped jobs have ``case_id: null``.

        ``state`` accepts a single state value (``pending``, ``running``,
        ``done``, ``failed``, ``cancelled``, ``orphaned``, ``interrupted``,
        ``assigned``) OR the alias ``live`` — which expands to the
        four-state union (pending, assigned, running, orphaned), the
        same set the cancel-all endpoint targets. Prefer ``state=live``
        over ``state=running`` when the operator wants "everything not
        yet terminal"; ``state=running`` alone misses assigned +
        orphaned rows and appears to disagree with the RecentJobs UI
        during cancel storms.
        """

        store: JobsStore = app.state.jobs_store
        return await store.list_recent(
            limit=limit,
            workflow_id=workflow_id,
            case_id=case_id,
            state=state,
            algorithm_name=algorithm_name,
            order=order,
            include_cases=include_cases,
        )

    @app.post("/api/nodes/{node_id}/code-baseline", tags=["packs"])
    async def refresh_code_baseline(node_id: str, body: dict[str, str]) -> dict:
        from hololab.protocol.messages import CodeIdentityReq

        session = app.state.registry.get_session(node_id)
        if session is None or not getattr(session, "content_identity", False):
            raise HTTPException(409, "Node unavailable or requires content identity upgrade")
        name, version = body.get("name", ""), body.get("version", "")
        wire_name, wire_version = offered_identity(session.packs, name, version)
        req_id = str(uuid.uuid4())
        response = await _await_node_reply(
            app,
            session,
            "code_identity_req",
            CodeIdentityReq(
                req_id=req_id,
                algorithm_name=wire_name,
                algorithm_version=wire_version,
                refresh_cold=True,
            ),
            req_id,
            pending_key="pending_code_identities",
            timeout_s=300,
        )
        if response.get("error"):
            raise HTTPException(422, response["error"])
        return response["record"]

    @app.get(
        "/api/jobs/{job_id}",
        response_model=JobDetail,
        tags=["jobs"],
        summary="One job with full params + input_handles + fail info.",
    )
    async def get_job(job_id: str) -> dict[str, Any]:
        store: JobsStore = app.state.jobs_store
        job = await store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        result = _job_to_json(
            job, output_handles=await _output_handles_by_port(app.state.handles, job.job_id)
        )
        result["case_id"] = await store.resolve_case_id(job_id)
        result["code_identity"] = await store.get_code_identity(job_id)
        from hololab.publication_notes import notes_for

        result["published_as"] = (await notes_for(app.state.db, job.snapshot_id)).get(
            job.graph_node_id, []
        )
        return result

    @app.get(
        "/api/jobs/{job_id}/log",
        response_model=LogTail,
        tags=["jobs"],
        summary="Tail persisted stdout / stderr for one job.",
    )
    async def tail_job_log(
        job_id: str,
        tail: int = 200,
        stream: str = "both",
    ) -> dict[str, Any]:
        """Server-side stored logs (append-only ``job_logs`` table).

        Frontends generally consume live lines over the WS ``log_chunk``
        broadcast. This REST endpoint is for agents / scripts that want
        the last ``tail`` lines of a completed run without holding a
        socket open. ``stream=stdout|stderr|both`` (default both,
        interleaved in insertion order — matches the wall-clock ordering
        the algorithm actually printed).
        """

        store: JobsStore = app.state.jobs_store
        # 404 rather than empty tail on unknown job so callers can tell
        # "no logs yet" from "no such job".
        job = await store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")

        logs: LogStore = app.state.logs
        try:
            data = await logs.tail(job_id, n=tail, stream=stream)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"job_id": job_id, **data}

    @app.post("/api/jobs/run")
    async def run_job(body: dict[str, Any]) -> dict[str, Any]:
        """Ad-hoc single-job trigger (MVP; the full graph runner is later).

        Body:
            algorithm_name, algorithm_version, params (dict),
            input_handles (dict), workflow_id (optional).
        """

        registry: NodeRegistry = app.state.registry
        store: JobsStore = app.state.jobs_store
        hub: FrontendHub = app.state.hub

        try:
            algorithm_name = body["algorithm_name"]
            algorithm_version = body["algorithm_version"]
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=f"missing field: {exc}") from exc

        params = body.get("params", {}) or {}
        input_handles = body.get("input_handles", {}) or {}
        workflow_id = body.get("workflow_id", f"adhoc-{uuid.uuid4()}")

        try:
            validate_identity(algorithm_name, algorithm_version)
            session = registry.find_session_for_pack(algorithm_name, algorithm_version)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if session is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"no online node has pack {algorithm_name}@{algorithm_version}; "
                    "check /api/nodes"
                ),
            )

        from hololab.gateway.preparation import prepare_execution
        from hololab.gateway.workflows import GraphNode

        try:
            prepared = await prepare_execution(
                app,
                WorkflowGraph(
                    nodes=[
                        GraphNode(
                            id="adhoc",
                            algorithm_name=algorithm_name,
                            algorithm_version=algorithm_version,
                            params=params,
                            assigned_node_id=session.node_id,
                        )
                    ]
                ),
            )
            from hololab.gateway.preparation import capture_code_identities

            await capture_code_identities(app, prepared)
            params = prepared.nodes[0].params
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        from hololab.gateway.artifact_roots import resolve_job_workspace_root

        try:
            _, ws_override = await resolve_job_workspace_root(app.state.db, workflow_id, session)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        job = Job(
            job_id=str(uuid.uuid4()),
            workflow_id=workflow_id,
            snapshot_id=None,
            algorithm_name=algorithm_name,
            algorithm_version=algorithm_version,
            params=params,
            input_handles=input_handles,
            state=JobState.PENDING,
        )
        await store.create(job)
        await store.set_code_identity(job.job_id, prepared.nodes[0].code_identity)
        _push_job_update(hub, job)

        # Transition to ASSIGNED and send to node.
        assigned = JobStateMachine.transition(job, JobState.ASSIGNED, node_id=session.node_id)
        kind, payload = event_from_transition(job, assigned)
        await store.update(assigned, kind, payload)
        _push_job_update(hub, assigned)

        wire_name, wire_version = offered_identity(
            session.packs, assigned.algorithm_name, assigned.algorithm_version
        )
        assign_msg = JobAssign(
            code_identity=prepared.nodes[0].code_identity,
            job_id=assigned.job_id,
            workflow_id=assigned.workflow_id,
            algorithm_name=wire_name,
            algorithm_version=wire_version,
            params=assigned.params,
            input_handles=assigned.input_handles,
            workspace_root=ws_override,
        )
        frame = encode("job_assign", assign_msg, v=session.protocol_v)
        async with session.send_lock:
            await session.ws.send_text(frame)
        await store.record_event(assigned.job_id, "dispatch_sent", {"node_id": session.node_id})

        return {
            "job_id": assigned.job_id,
            "node_id": session.node_id,
            "state": assigned.state.value,
        }

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        registry: NodeRegistry = app.state.registry
        store: JobsStore = app.state.jobs_store
        hub: FrontendHub = app.state.hub

        job = await store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")

        result = await _cancel_one_job(registry, store, hub, job)
        cascaded = await _cascade_cancel_shards(registry, store, hub, job)
        return {
            "job_id": job_id,
            "state": result["state"],
            "already_terminal": result["already_terminal"],
            "cascaded": cascaded,
        }

    @app.post("/api/snapshots/{snapshot_id}/cancel-jobs")
    async def cancel_snapshot_jobs(snapshot_id: str) -> dict[str, Any]:
        store: JobsStore = app.state.jobs_store
        registry: NodeRegistry = app.state.registry
        hub: FrontendHub = app.state.hub

        rows = await store.list_by_snapshot(snapshot_id)
        live = [r for r in rows if r["state"] in _LIVE_JOB_STATES]
        return await _cancel_many_by_rows(registry, store, hub, live)

    @app.post("/api/nodes/{node_id}/cancel-jobs")
    async def cancel_node_jobs(node_id: str) -> dict[str, Any]:
        store: JobsStore = app.state.jobs_store
        registry: NodeRegistry = app.state.registry
        hub: FrontendHub = app.state.hub

        live = await store.list_recent(limit=500, state="live")
        live = [r for r in live if r.get("node_id") == node_id]
        return await _cancel_many_by_rows(registry, store, hub, live)

    @app.post("/api/jobs/cancel-all")
    async def cancel_all_jobs() -> dict[str, Any]:
        store: JobsStore = app.state.jobs_store
        registry: NodeRegistry = app.state.registry
        hub: FrontendHub = app.state.hub

        live = await store.list_recent(limit=500, state="live")
        return await _cancel_many_by_rows(registry, store, hub, live)

    @app.api_route("/proxy/{node_id}/{path:path}", methods=["GET", "HEAD"])
    async def proxy(node_id: str, path: str, request: Request) -> Any:
        return await proxy_get(node_id, path, request, app.state.registry)

    @app.get("/pack-assets/{node_id}/{name}/{version}/{path:path}")
    async def pack_asset(node_id: str, name: str, version: str, path: str, request: Request) -> Any:
        """Proxy a pack-owned node-viewer asset from its producing node."""
        try:
            validate_identity(name, version)
            session = app.state.registry.get_session(node_id)
            if session is None:
                raise HTTPException(status_code=404, detail="node unavailable")
            wire_name, wire_version = offered_identity(session.packs, name, version)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        route = (
            f"/_scoped_pack/{wire_name}/{wire_version}/{path}"
            if "/" in wire_name
            else f"/_pack/{wire_name}/{wire_version}/{path}"
        )
        return await proxy_get(node_id, route, request, app.state.registry)

    @app.get("/scoped-pack-assets/{node_id}/{scope}/{name}/{version}/{path:path}")
    async def scoped_pack_asset(
        node_id: str, scope: str, name: str, version: str, path: str, request: Request
    ) -> Any:
        return await pack_asset(node_id, f"{scope}/{name}", version, path, request)

    @app.websocket("/ws/node")
    async def ws_node(ws: WebSocket) -> None:
        await ws.accept()
        await _handle_node_socket(app, ws)

    @app.websocket("/ws/file-tunnel")
    async def ws_file_tunnel(ws: WebSocket) -> None:
        """Accept a node-initiated preview stream, never a browser socket."""
        node_id = ws.query_params.get("node_id")
        session_id = ws.query_params.get("session_id")
        token = ws.query_params.get("token")
        session = app.state.registry.get_session(node_id or "")
        if (
            session is None
            or session.session_id != session_id
            or not token
            or not secrets.compare_digest(token, session.tunnel_token)
        ):
            await ws.close(code=1008)
            return
        await ws.accept()
        connection = TunnelConnection(
            node_id=session.node_id,
            session_id=session.session_id,
            ws=ws,
            registry=app.state.tunnels,
        )
        await app.state.tunnels.attach(connection)
        await connection.run()

    @app.websocket("/ws/frontend")
    async def ws_frontend(ws: WebSocket) -> None:
        await ws.accept()
        await _handle_frontend_socket(app, ws)


# ---------------------------------------------------------------------------
# Node socket handler
# ---------------------------------------------------------------------------


def _reload_gateway_types() -> None:
    """Only locally configured sources can supply gateway assets and hooks."""
    import yaml

    from hololab.node.config import load_node_config, node_config_path
    from hololab.type_registry import configure

    roots = []
    if node_config_path().is_file():
        try:
            roots = load_node_config().pack_dirs
        except (OSError, ValueError, yaml.YAMLError) as exc:
            log.warning("could not load gateway-local type sources", error=str(exc))
    configure(roots)


async def _handle_node_socket(app: FastAPI, ws: WebSocket) -> None:
    """Full lifecycle: register → route messages → cleanup on disconnect."""

    registry: NodeRegistry = app.state.registry
    store: JobsStore = app.state.jobs_store
    handles: HandleBook = app.state.handles
    hub: FrontendHub = app.state.hub
    logs: LogStore = app.state.logs

    session = None

    try:
        # Step 1: first frame must be register.
        raw = await ws.receive_text()
        env, payload = decode(raw)
        if env.kind != "register" or not isinstance(payload, Register):
            await ws.send_text(
                encode(
                    "register_err",
                    RegisterErr(code="protocol", message="first frame must be register"),
                )
            )
            await ws.close()
            return

        try:
            chosen_v = negotiate_version(payload.v_min, payload.v_max)
        except ValueError as exc:
            await ws.send_text(
                encode(
                    "register_err",
                    RegisterErr(code="version_mismatch", message=str(exc)),
                )
            )
            await ws.close()
            return

        try:
            session = await registry.register(
                ws=ws,
                node_name=payload.node_name,
                packs=payload.packs,
                envs=payload.envs,
                gpu=payload.gpu,
                advertised_url=payload.advertised_url,
                file_server_host=payload.file_server_host,
                file_server_port=payload.file_server_port,
                protocol_v=chosen_v,
                node_id=payload.node_id,
                node_token=payload.node_token,
                workspace_root=payload.workspace_root,
                legacy_workspace_roots=payload.legacy_workspace_roots,
                flops_executor_id=payload.flops_executor_id,
                packs_dir=payload.packs_dir,
                pack_dirs=payload.pack_dirs,
                install_destination=payload.install_destination,
                pack_sources=payload.pack_sources,
            )
        except NodeAuthError as exc:
            log.warning(
                "node register auth failed",
                node_id=payload.node_id,
                node_name=payload.node_name,
                reason=str(exc),
            )
            await ws.send_text(
                encode(
                    "register_err",
                    RegisterErr(code="auth_failed", message=str(exc)),
                )
            )
            await ws.close()
            return

        ok = RegisterOk(
            node_id=session.node_id,
            session_id=session.session_id,
            protocol_v=chosen_v,
            node_token=session.token_issued,
            tunnel_token=session.tunnel_token,
        )
        async with session.send_lock:
            await ws.send_text(encode("register_ok", ok, v=chosen_v))
        session.intrinsics = list(payload.intrinsics)
        session.library_wakeup = payload.library_wakeup
        session.content_identity = payload.content_identity
        session.case_data_identity = payload.case_data_identity
        session.environment_checks = payload.environment_checks
        session.registry_v1 = payload.registry_v1
        session.pack_install_v1 = payload.pack_install_v1
        session.job_workspace_root = payload.job_workspace_root
        signal_work(app)

        log.info(
            "node connected",
            node_id=session.node_id,
            node_name=session.node_name,
            packs=len(session.packs),
        )

        hub.broadcast(_compact_node_online_frame(session, v=chosen_v))

        # Reconcile any DB rows this node still owns that we flipped to
        # ``orphaned`` on gateway startup. We do this AFTER emitting
        # ``node_online`` so a frontend watching a live workflow
        # already sees the node dot flip green before its orphaned
        # shard dots start refilling with real state.
        await asyncio.to_thread(_reload_gateway_types)
        await _reconcile_orphaned_on_register(store, hub, session, payload.running_jobs)

        async def _warm_catalog_cache() -> None:
            with contextlib.suppress(Exception):
                await registry.catalog_projection()
                if os.environ.get("PYTEST_CURRENT_TEST") is None and not getattr(
                    app.state, "_gc_frozen_after_warmup", False
                ):
                    app.state._gc_frozen_after_warmup = True
                    gc.collect()
                    gc.freeze()

        warmup_task = asyncio.create_task(_warm_catalog_cache(), name="hololab-catalog-warmup")
        app.state._catalog_warmup_task = warmup_task

        # A concurrent sender can observe the close before the receive
        # loop. In that case Starlette rejects another receive_text call.
        while ws.application_state is WebSocketState.CONNECTED:
            try:
                raw = await ws.receive_text()
            except RuntimeError:
                if ws.application_state is WebSocketState.DISCONNECTED:
                    break
                raise
            if registry.get_session(session.node_id) is not session:
                await ws.close()
                break
            try:
                env, payload = decode(raw)
            except ValueError as exc:
                log.warning("bad frame from node", node_id=session.node_id, error=str(exc))
                continue

            await _dispatch_node_frame(
                env.kind, payload, session, store, handles, hub, registry, logs, app
            )

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("node socket error", error=str(exc), exc_info=True)
    finally:
        if session is not None and registry.get_session(session.node_id) is session:
            _cancel_env_broadcast(app, session.node_id)
            # Flip this node's ``assigned`` / ``running`` rows to
            # ``orphaned`` before marking the session offline. Without
            # this, a mid-flight WS drop (keepalive ping timeout,
            # transient network hiccup) leaves in-flight rows stuck
            # forever: the terminal ``job_done`` / ``job_fail`` frames
            # went out with the socket, and neither the register-time
            # reconciler nor the orphan sweeper touch rows still in
            # ``assigned`` / ``running``. Reconciliation on the next
            # ``register`` will hoist any the node still claims back to
            # RUNNING; whatever the node no longer claims becomes
            # INTERRUPTED, and the parent fanout finally unblocks.
            try:
                flipped = await mark_stuck_jobs_orphaned_for_node(app.state.db, session.node_id)
                for jid in flipped:
                    job = await store.get(jid)
                    if job is not None:
                        _push_job_update(hub, job)
                if flipped:
                    log.info(
                        "mid-flight orphan flip",
                        node_id=session.node_id,
                        count=len(flipped),
                    )
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "mid-flight orphan flip failed",
                    node_id=session.node_id,
                    error=str(exc),
                )
            await registry.mark_offline(session.node_id, expected_session=session)
            if registry.get_session(session.node_id) is None:
                hub.broadcast(
                    encode(
                        "node_offline",
                        NodeOffline(node_id=session.node_id, reason="disconnect"),
                        v=session.protocol_v,
                    )
                )
                log.info("node disconnected", node_id=session.node_id)


async def _await_node_reply(
    app: FastAPI,
    session: Any,
    frame_kind: str,
    frame_payload: Any,
    req_id: str,
    *,
    pending_key: str = "pending_config_replies",
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Send a request-frame to ``session``'s node and await its matching ``_resp``.

    Correlation is by ``req_id`` — the node echoes it verbatim in the
    response frame. The dispatcher (:func:`_dispatch_node_frame`)
    resolves the pending future when the reply arrives; we time out
    with 504 if the node doesn't answer within ``timeout_s``.

    ``pending_key`` names the ``app.state`` attribute holding the
    correlation dict for this frame family; different frame types use
    separate maps so a config-reply future isn't fed a stray
    artifact-check reply.
    """

    pending: dict[str, asyncio.Future[Any]] = getattr(app.state, pending_key)
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    if pending_key in (
        "pending_resource_lenses",
        "pending_process_terminations",
        "pending_path_browses",
        "pending_parameter_preparations",
        "pending_code_identities",
        "pending_case_data_identities",
        "pending_capabilities",
        "pending_pack_status",
        "pending_pack_installs",
        "pending_pack_reloads",
    ):
        fut.node_session = session
    pending[req_id] = fut

    try:
        frame = encode(frame_kind, frame_payload, v=session.protocol_v)
        try:
            async with session.send_lock:
                await session.ws.send_text(frame)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"send failed: {exc}") from exc
        try:
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="node did not reply in time") from exc
    finally:
        pending.pop(req_id, None)


# Backwards-compat shim — ``_await_config_reply`` still exists because
# tests import the config-reply flow by that name. Delegates to the
# generic helper.
async def _await_config_reply(
    app: FastAPI,
    session: Any,
    frame_kind: str,
    frame_payload: Any,
    req_id: str,
    *,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    return await _await_node_reply(
        app,
        session,
        frame_kind,
        frame_payload,
        req_id,
        pending_key="pending_config_replies",
        timeout_s=timeout_s,
    )


async def _resolve_handle_tags(
    handle: Handle,
    *,
    registry: NodeRegistry,
    jobs_store: JobsStore,
    workflows: WorkflowStore,
) -> list[str]:
    """Best-effort ``tags_from`` resolution for one handle's read response.

    Companion to the write-time resolver at ``handle_register`` — kept as a
    read-time fallback so handles registered before that resolver shipped
    (or under a since-deleted workflow) still surface concrete tags to the
    frontend viewer registry. The workflow store + registry catalog only
    fire when the raw tags carry ``any``; concrete-tag handles short-
    circuit here, before loading the job or catalog, with zero I/O.
    """

    if "any" not in handle.tags or not handle.job_id or not handle.output_port_name:
        return list(handle.tags)
    job = await jobs_store.get(handle.job_id)
    if job is None:
        return list(handle.tags)
    graph = await _handle_producer_graph(job, workflows)
    if graph is None or job.graph_node_id is None:
        return list(handle.tags)
    node_by_id = {node.id: node for node in graph.nodes}
    node = node_by_id.get(job.graph_node_id)
    if node is None:
        return list(handle.tags)
    from hololab.gateway.array_assemble import port_view
    from hololab.gateway.workflows import effective_output_tags

    keys = _upstream_output_pack_keys(graph, node.id)
    packs_by_key = packs_by_key_from_catalog(registry.catalog_json(keys=keys))
    pack = port_view(node, packs_by_key)
    if pack is None:
        return list(handle.tags)
    resolved = effective_output_tags(
        node, pack, handle.output_port_name, graph, node_by_id, packs_by_key
    )
    return resolved or list(handle.tags)


async def _resolve_handle_display_meta(
    handle: Handle,
    *,
    registry: NodeRegistry,
    jobs_store: JobsStore,
    workflows: WorkflowStore,
    measure_dimensions: bool = True,
) -> tuple[Any, list[str] | None, list[int] | None, list[str]]:
    """Compute (preview, dim_labels, dim_sizes, resolved_tags) in one pass.

    Shared by ``/api/handles/{id}`` and ``/api/handles/{id}/summary`` so
    the frontend gets the same resolved preview + dims from either
    endpoint. The preview walks precedence:

        explicit manifest ``preview:`` block + scanned type preview policy
        (see ``hololab.gateway.tag_viewers.infer_preview_for_output``)

    dims come from the producing port's ``dim_labels`` (via
    :meth:`NodeRegistry.get_output_port_spec` — one manifest load, both
    fields) +, for the handle-info endpoint, a filesystem walk
    (:func:`dim_info_for_handle`).  The summary endpoint passes
    ``measure_dimensions=False`` because its own single summary walk
    produces the same values.

    All fields are best-effort: legacy handles with no ``job_id`` (or a
    handle whose producing job was pruned) get ``preview=None`` +
    ``dim_labels=None``, and the caller falls back to whatever the
    catalog spec + static tags say.

    Return type on ``preview`` is ``Any`` to avoid importing the manifest
    schema into this module's top-level; the ``HandleInfo`` / ``HandleSummary``
    response models own the concrete ``OutputPreview`` type.
    """

    from hololab.gateway.handle_summary import dim_info_for_handle
    from hololab.gateway.tag_viewers import infer_preview_for_output

    resolved_tags = await _resolve_handle_tags(
        handle, registry=registry, jobs_store=jobs_store, workflows=workflows
    )

    port_spec: Any = None
    job: Any = None
    if handle.job_id and handle.output_port_name:
        job = await jobs_store.get(handle.job_id)
        if job is not None:
            port_spec = registry.get_output_port_spec(
                job.algorithm_name, job.algorithm_version, handle.output_port_name
            )

    explicit_preview = port_spec.preview if port_spec is not None else None

    raw_dim_labels = None
    if job is not None and job.algorithm_name == "@builtin/array-assemble":
        raw_dim_labels = await _resolve_derived_dim_labels(
            job, handle.output_port_name, registry=registry, workflows=workflows
        )
    if port_spec is not None:
        raw_dim_labels = list(port_spec.dim_labels) or ([""] if port_spec.arrayed else [])
        if job is not None:
            derived = await _resolve_derived_dim_labels(
                job,
                handle.output_port_name,
                registry=registry,
                workflows=workflows,
            )
            if derived is not None:
                raw_dim_labels = derived
            elif port_spec.dim_labels_from_input or port_spec.tags_from:
                raw_dim_labels = None  # unresolved generic shape, not a fabricated one
            else:
                if port_spec.dim_labels_from:
                    dynamic = job.params.get(port_spec.dim_labels_from)
                    if isinstance(dynamic, list) and all(isinstance(x, str) for x in dynamic):
                        raw_dim_labels = list(dynamic)
                if getattr(job, "expected_shards", None) is not None:
                    raw_dim_labels = ["", *raw_dim_labels]
    preview = infer_preview_for_output(
        explicit_preview, resolved_tags, handle.storage, bool(raw_dim_labels)
    )
    # A generic producer may register `any`; measurement uses its resolved leaf
    # tag so arrays of image FILES are not mistaken for directories of bundles.
    if not measure_dimensions:
        # ``/summary`` immediately calls ``summarize_handle``, which
        # measures the exact same tree and returns the authoritative sizes.
        # Keep labels so it knows the requested depth, but skip the duplicate
        # scan here.
        return preview, raw_dim_labels or None, None, resolved_tags

    # Keep this compact shape probe on the event loop.  The implementation
    # uses ``scandir`` and normally completes in a few milliseconds; sending
    # every cold-canvas lookup to the shared default executor makes its Python
    # sorting/object work contend under the GIL and introduces multi-second
    # queueing behind the other seven metadata requests.  The genuinely
    # heavier full directory summary remains off-loop above.
    dim_labels, dim_sizes = dim_info_for_handle(
        replace(handle, tags=resolved_tags), dim_labels=raw_dim_labels
    )
    return preview, dim_labels, dim_sizes, resolved_tags


async def _resolve_derived_dim_labels(
    job: Any,
    output_port_name: str,
    *,
    registry: NodeRegistry,
    workflows: WorkflowStore,
) -> list[str] | None:
    """Walk the workflow snapshot to resolve ``dim_labels_from_input`` derivations.

    Loads the snapshot/draft graph the job belongs to, indexes the pack
    catalog, and delegates to
    :func:`hololab.gateway.workflows.effective_output_dim_labels` which
    recursively resolves upstream labels and applies ``drop_outer``.

    Returns ``None`` when any hop is missing (no snapshot on job, node
    absent from graph, pack offline, wire not yet connected). The caller
    then leaves labels off entirely so the chip shows the scalar form
    rather than a fabricated shape.
    """

    from hololab.gateway.workflows import (
        effective_output_dim_labels,
        packs_by_key_from_catalog,
    )

    graph = await _handle_producer_graph(job, workflows)
    if graph is None or job.graph_node_id is None:
        return None

    node_by_id = {n.id: n for n in graph.nodes}
    graph_node = node_by_id.get(job.graph_node_id)
    if graph_node is None:
        return None

    keys = _upstream_output_pack_keys(graph, graph_node.id)
    packs_by_key = packs_by_key_from_catalog(registry.catalog_json(keys=keys))
    from hololab.gateway.array_assemble import port_view

    pack = port_view(graph_node, packs_by_key)
    if pack is None:
        return None

    # Job identity determines whether this handle is one invocation or the
    # aggregate. A shard must not acquire its parent's extra collection axis.
    graph_node = graph_node.model_copy(
        update={
            "params": job.params,
            "arrayed_toggle": getattr(job, "expected_shards", None) is not None,
        }
    )
    node_by_id[graph_node.id] = graph_node
    return effective_output_dim_labels(
        graph_node, pack, output_port_name, graph, node_by_id, packs_by_key
    )


async def _handle_producer_graph(job: Job, workflows: WorkflowStore) -> WorkflowGraph | None:
    if job.snapshot_id:
        graph = await workflows.get_snapshot_preview_graph(job.snapshot_id)
        if graph is not None:
            return graph
    if job.workflow_id:
        draft = await workflows.get_draft(job.workflow_id)
        if draft is not None:
            return draft.graph
    return None


def _upstream_output_pack_keys(graph: WorkflowGraph, graph_node_id: str) -> set[tuple[str, str]]:
    """Tags and labels only follow incoming wires from the producing node."""
    incoming: dict[str, list[str]] = {}
    for edge in graph.edges:
        incoming.setdefault(edge.target, []).append(edge.source)
    related = {graph_node_id}
    pending = [graph_node_id]
    while pending:
        for parent in incoming.get(pending.pop(), ()):
            if parent not in related:
                related.add(parent)
                pending.append(parent)
    return {
        (node.algorithm_name, node.algorithm_version)
        for node in graph.nodes
        if node.id in related and node.kind == "algorithm" and node.algorithm_name
    }


def _artifact_row_to_json(row: Any) -> dict[str, Any]:
    """Flat row → dict — kept next to the Artifacts endpoints for locality.

    ArtifactRow is a dataclass so ``dataclasses.asdict`` works, but going
    manual gives us a stable field order in the JSON response, which
    helps when diffing agent transcripts.
    """

    return {
        "handle_id": row.handle_id,
        "node_id": row.node_id,
        "node_name": row.node_name,
        "workflow_id": row.workflow_id,
        "workflow_name": row.workflow_name,
        "snapshot_id": row.snapshot_id,
        "job_id": row.job_id,
        "algorithm_name": row.algorithm_name,
        "algorithm_version": row.algorithm_version,
        "output_port_name": row.output_port_name,
        "tags": row.tags,
        "storage": row.storage,
        "path": row.path,
        "size_bytes": row.size_bytes,
        "created_ts": row.created_ts,
        "deleted_ts": row.deleted_ts,
        "state": row.state,
        "live_size_bytes": row.live_size_bytes,
        "live_mtime": row.live_mtime,
    }


def _update_session_from_config(session: Any, cfg: dict[str, Any]) -> None:
    """Mirror a node's effective live config into its gateway session."""

    if "envs" in cfg and isinstance(cfg["envs"], dict):
        session.envs = dict(cfg["envs"])
    node_name = cfg.get("node_name")
    if isinstance(node_name, str) and node_name:
        session.node_name = node_name
    new_primary = cfg.get("workspace_root")
    if isinstance(new_primary, str) and new_primary:
        session.workspace_root = new_primary
    new_legacy = cfg.get("legacy_workspace_roots")
    if isinstance(new_legacy, list):
        session.legacy_workspace_roots = [str(p) for p in new_legacy]
    if "advertised_url" in cfg:
        value = cfg.get("advertised_url")
        session.advertised_url = value if isinstance(value, str) and value else None
    if "flops_executor_id" in cfg:
        value = cfg.get("flops_executor_id")
        session.flops_executor_id = value if isinstance(value, str) and value else None
    new_pack_dirs = cfg.get("pack_scan_dirs", cfg.get("pack_dirs"))
    if isinstance(new_pack_dirs, list):
        session.pack_dirs = [str(p) for p in new_pack_dirs]
        session.packs_dir = cfg.get("packs_dir") or (
            session.pack_dirs[0] if session.pack_dirs else None
        )
    if "install_destination" in cfg:
        session.install_destination = cfg["install_destination"]


async def _dispatch_node_frame(
    kind: str,
    payload: Any,
    session: Any,
    store: JobsStore,
    handles: HandleBook,
    hub: FrontendHub,
    registry: NodeRegistry,
    logs: LogStore,
    app: FastAPI,
) -> None:
    """Route an incoming frame from a connected node."""

    # Any frame from the node is proof of life — tickle the liveness
    # timestamp before doing any per-frame work. Prevents the sweeper
    # from declaring a working node dead when a fan-out saturates the
    # node's single ``_send_lock`` (runtime.py:184): 8 shards x log
    # flushes every ``LOG_FLUSH_INTERVAL=0.5s`` + progress + register
    # frames queue up, and a ``heartbeat`` frame every 15 s can wait
    # far longer than 45 s to reach the wire under TCP backpressure or
    # CPU pressure. The heartbeat interval + deadline are still the
    # authoritative timing for a genuinely-silent node (asyncio loop
    # stuck, WS half-dead): no frame of any kind arrives, so the
    # deadline still fires.
    session.last_heartbeat_ts = time.time()

    if kind in (
        "prepare_params_resp",
        "code_identity_resp",
        "case_data_identity_resp",
        "capability_resp",
        "pack_status_resp",
        "pack_install_resp",
        "pack_reload_resp",
    ):
        pending = (
            app.state.pending_pack_reloads
            if kind == "pack_reload_resp"
            else app.state.pending_pack_installs
            if kind == "pack_install_resp"
            else app.state.pending_pack_status
            if kind == "pack_status_resp"
            else app.state.pending_capabilities
            if kind == "capability_resp"
            else app.state.pending_code_identities
            if kind == "code_identity_resp"
            else app.state.pending_case_data_identities
            if kind == "case_data_identity_resp"
            else app.state.pending_parameter_preparations
        )
        future = pending.get(payload.req_id)
        if future is not None and getattr(future, "node_session", None) is session:
            pending.pop(payload.req_id, None)
            if not future.done():
                future.set_result(payload.model_dump())
        return

    if kind == "heartbeat":
        assert isinstance(payload, Heartbeat)
        return

    if kind == "node_metrics":
        assert isinstance(payload, NodeMetrics)
        metrics: MetricsStore = app.state.metrics
        stamped = metrics.record(session.node_id, payload)
        # Rebroadcast to every connected frontend so the "server pulse"
        # panel updates in real time. The stamped copy carries node_id
        # in the payload so subscribers can key without inspecting the
        # envelope.
        hub.broadcast(encode("node_metrics", stamped, v=session.protocol_v))
        return

    if kind in ("node_config_get_resp", "node_config_set_resp"):
        # Resolve the pending REST call keyed by the correlation ``req_id``.
        assert isinstance(payload, (NodeConfigGetResp, NodeConfigSetResp))
        pending = getattr(app.state, "pending_config_replies", None)
        if pending is not None:
            fut = pending.pop(payload.req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(payload.model_dump())
        return

    if kind == "node_config_updated":
        _update_session_from_config(session, payload.config)
        return

    if kind == "ensure_constant_resp":
        entry = getattr(app.state, "pending_constants", {}).get(payload.req_id)
        if entry is not None and entry[0] is session and not entry[1].done():
            entry[1].set_result(payload)
        return

    if kind == "path_browse_resp":
        pending = app.state.pending_path_browses
        entry = pending.get(payload.req_id)
        if entry is not None and getattr(entry, "node_session", None) is session:
            pending.pop(payload.req_id, None)
            if not entry.done():
                entry.set_result(payload.model_dump())
        return

    if kind in ("resource_lens_resp", "process_terminate_resp"):
        pending = (
            app.state.pending_resource_lenses
            if kind == "resource_lens_resp"
            else app.state.pending_process_terminations
        )
        # Bind a reply to the requesting node session, not just a request ID.
        entry = pending.get(payload.req_id)
        if entry is not None and getattr(entry, "node_session", None) is session:
            pending.pop(payload.req_id, None)
            if not entry.done():
                entry.set_result(payload.model_dump())
        return

    if kind == "handle_check_resp":
        assert isinstance(payload, HandleCheckResp)
        pending = getattr(app.state, "pending_handle_checks", None)
        if pending is not None:
            fut = pending.pop(payload.req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(payload.model_dump())
        return

    if kind == "artifact_delete_resp":
        assert isinstance(payload, ArtifactDeleteResp)
        pending = getattr(app.state, "pending_artifact_deletes", None)
        if pending is not None:
            fut = pending.pop(payload.req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(payload.model_dump())
        return

    if kind == "packs_updated":
        assert isinstance(payload, PacksUpdated)
        if payload.type_roots is not None:
            session.pack_dirs = payload.type_roots
        await asyncio.to_thread(_reload_gateway_types)
        await registry.replace_packs(
            session.node_id, payload.packs, payload.envs, expected_session=session
        )
        if registry.get_session(session.node_id) is not session:
            return
        # Notify frontend subscribers by re-emitting node_online with new packs.
        _cancel_env_broadcast(app, session.node_id)
        hub.broadcast(_compact_node_online_frame(session))
        log.info("packs updated", node_id=session.node_id, count=len(payload.packs))
        return

    if kind == "environment_updated":
        assert isinstance(payload, EnvironmentUpdated)
        changed = await registry.replace_environment_evidence(
            session.node_id, payload.evidence, expected_session=session
        )
        if not changed:
            return
        # Catalog readers poll this state; coalesce per-pack evidence bursts
        # into one compact node_online broadcast so capability sweeps do not
        # flood the gateway event loop or browser HTTP/1.1 connection pool.
        _schedule_env_broadcast(app, hub, registry, session)
        log.info(
            "environment evidence updated", node_id=session.node_id, count=len(payload.evidence)
        )
        return

    if kind == "job_ack":
        assert isinstance(payload, JobAck)
        job = await store.get(payload.job_id)
        if job is not None and (job.node_id is None or job.node_id == session.node_id):
            await store.record_event(payload.job_id, "node_received", {"node_id": session.node_id})
        return

    if kind == "job_started":
        assert isinstance(payload, JobStarted)
        job = await store.get(payload.job_id)
        if job is None or (job.node_id is not None and job.node_id != session.node_id):
            return
        if job.state is JobState.ASSIGNED:
            running = JobStateMachine.transition(job, JobState.RUNNING)
            kind_ev, ev_payload = event_from_transition(job, running)
            await store.update(running, kind_ev, ev_payload)
            await store.record_event(payload.job_id, "subprocess_started", {"pid": payload.pid})
            _push_job_update(hub, running)
        return

    if kind == "job_progress":
        assert isinstance(payload, JobProgress)
        job = await store.get(payload.job_id)
        if job is None:
            return
        try:
            if job.state is JobState.ASSIGNED:
                new = JobStateMachine.transition(
                    job,
                    JobState.RUNNING,
                    progress_current=payload.current,
                    progress_total=payload.total,
                )
            else:
                # Same state; overwrite progress in place via a no-op transition.
                # We can't call transition() to stay in the same state (self-edges
                # are not modeled); use dataclass replace so every identity field
                # (graph_node_id, parent_job_id, shard_element_id(s),
                # expected_shards, reused_from_job_id, ...) is preserved on the
                # downstream ``job_update`` broadcast.
                new = replace(
                    job,
                    progress_current=payload.current,
                    progress_total=payload.total,
                    updated_ts=time.time(),
                )
        except Exception:
            return
        await store.update(new, "progress", f'{{"c":{payload.current},"t":{payload.total}}}')
        _push_job_update(hub, new)
        return

    if kind == "preview_ready":
        assert isinstance(payload, PreviewReady)
        job = await store.get(payload.job_id)
        # PreviewReady is a non-terminal data-plane event.  It must belong
        # to the node that owns the job; accepting arbitrary job ids here
        # would let one trusted node scribble on another node's canvas.
        if job is None or (job.node_id is not None and job.node_id != session.node_id):
            return
        hub.broadcast(
            encode(
                "preview_ready",
                payload.model_copy(update={"node_id": session.node_id}),
                v=session.protocol_v,
            )
        )
        return

    if kind == "job_log":
        assert isinstance(payload, JobLog)
        # Broadcast to frontends live, and persist to job_logs so the
        # REST tail endpoint can return them after the fact. Persistence
        # errors are logged but don't drop the broadcast — the live view
        # is what the user sees first.
        hub.broadcast(
            encode(
                "log_chunk",
                LogChunk(job_id=payload.job_id, lines=payload.lines, stream=payload.stream),
                v=session.protocol_v,
            )
        )
        try:
            await logs.append(payload.job_id, payload.stream, payload.lines)
        except Exception as exc:
            log.warning("job_log persist failed", job_id=payload.job_id, error=str(exc))
        # Nudge state to RUNNING if still ASSIGNED (first log line is a real signal).
        job = await store.get(payload.job_id)
        if job is not None and job.state is JobState.ASSIGNED:
            new = JobStateMachine.transition(job, JobState.RUNNING)
            kind_ev, ev_payload = event_from_transition(job, new)
            await store.update(new, kind_ev, ev_payload)
            _push_job_update(hub, new)
        return

    if kind == "job_done":
        assert isinstance(payload, JobDone)
        terminal_received_ts = time.time()
        job = await store.get(payload.job_id)
        if job is None:
            return
        # Silent packs (no stdout/stderr, e.g. ``array-length``) never emit a
        # ``job_log`` frame, so the ASSIGNED → RUNNING nudge above never
        # fires and ``job_done`` would trip IllegalTransition on the direct
        # ASSIGNED → DONE step. Insert the RUNNING transition transparently
        # so the state machine's DONE-follows-RUNNING invariant holds
        # regardless of whether the pack produced log output.
        if job.state is JobState.ASSIGNED:
            running = JobStateMachine.transition(job, JobState.RUNNING)
            kind_ev, ev_payload = event_from_transition(job, running)
            await store.update(running, kind_ev, ev_payload)
            _push_job_update(hub, running)
            job = running
        new = JobStateMachine.transition(job, JobState.DONE)
        kind_ev, ev_payload = event_from_transition(job, new)
        await store.update(new, kind_ev, ev_payload)
        log.info(
            "job terminal committed",
            job_id=new.job_id,
            frame_received_ts=terminal_received_ts,
            committed_ts=time.time(),
        )
        # V8 attribution: record this done job in the snapshot_jobs
        # bridge so Continue/Fork dispatch and list_by_snapshot see it.
        # ``run_snapshot`` writes the same row (belt-and-braces —
        # INSERT OR IGNORE — but also covers ad-hoc / single-node
        # dispatch that goes straight through here without touching
        # ``run_snapshot``).
        if new.snapshot_id and new.graph_node_id:
            snapshot_jobs_store: SnapshotJobsStore = app.state.snapshot_jobs
            await snapshot_jobs_store.attribute(new.snapshot_id, new.job_id, new.graph_node_id)
        # Fetch the handles this job registered and include them on the
        # done broadcast so the frontend's preview drawer can open without
        # a follow-up REST round trip.
        done_handles = await handles.list_by_job(new.job_id)
        # Facts are display enrichment, never part of the completion ACK.
        # Persist in the background so the next cold canvas has dimensions
        # without re-walking the artifact tree.
        from hololab.gateway.handle_facts import persist as persist_handle_facts

        for handle in done_handles:
            spec = registry.get_output_port_spec(
                new.algorithm_name, new.algorithm_version, handle.output_port_name or ""
            )
            labels = list(spec.dim_labels) if spec is not None else None
            task = asyncio.create_task(persist_handle_facts(app, handle, labels))
            task.add_done_callback(lambda _task: None)
        output_handles = {
            h.output_port_name: h.handle_id for h in done_handles if h.output_port_name
        }
        _push_job_update(hub, new, output_handles=output_handles or None)
        if new.parent_job_id is None and new.expected_shards is not None:
            for child in await store.terminalize_pending_children_of_terminal_parents([new.job_id]):
                _push_job_update(hub, child)
        return

    if kind == "job_fail":
        assert isinstance(payload, JobFail)
        job = await store.get(payload.job_id)
        if job is None:
            return
        target = (
            JobState.CANCELLED if payload.reason is JobFailReason.CANCELLED else JobState.FAILED
        )
        try:
            new = JobStateMachine.transition(
                job,
                target,
                fail_reason=payload.reason,
                fail_exit_code=payload.exit_code,
                fail_message=payload.message,
            )
        except Exception as exc:
            log.warning("failed transition on job_fail", error=str(exc))
            return
        kind_ev, ev_payload = event_from_transition(job, new)
        await store.update(new, kind_ev, ev_payload)
        _push_job_update(hub, new)
        if new.parent_job_id is None and new.expected_shards is not None:
            for child in await store.terminalize_pending_children_of_terminal_parents([new.job_id]):
                _push_job_update(hub, child)
        return

    if kind == "handle_register":
        assert isinstance(payload, HandleRegister)
        # Resolve ``tags_from`` at write time so the handle book stores runtime
        # truth (e.g. ``regroup.out`` on an image-typed wire is stored as
        # ``["image"]``, not the raw ``["any"]`` from the manifest). Any read
        # path — GET /api/handles/{id}, /summary, artifacts — then sees the
        # concrete class without recomputing. Skipped for concrete tags.
        resolved_tags = payload.tags
        if "any" in payload.tags and payload.job_id and payload.output_port_name:
            job_row = await store.get(payload.job_id)
            if job_row is not None:
                catalog_json = registry.catalog_json()
                packs_by_key = packs_by_key_from_catalog(catalog_json)
                resolved_tags = await resolve_handle_output_tags(
                    app.state.workflows,
                    packs_by_key,
                    snapshot_id=job_row.snapshot_id,
                    workflow_id=job_row.workflow_id,
                    graph_node_id=job_row.graph_node_id,
                    port_name=payload.output_port_name,
                    raw_tags=list(payload.tags),
                )
        await handles.register(
            Handle(
                handle_id=payload.handle_id,
                node_id=payload.node_id,
                storage=payload.storage,
                tags=resolved_tags,
                path=payload.path,
                size_bytes=payload.size_bytes,
                job_id=payload.job_id,
                output_port_name=payload.output_port_name,
            )
        )
        return

    if kind == "handle_locate_req":
        assert isinstance(payload, HandleLocateReq)
        handle = await handles.get(payload.handle_id)
        if handle is None:
            resp = HandleLocateResp(handle_id=payload.handle_id, not_found=True)
        elif handle.node_id == session.node_id:
            # Requester is the producer — use the local path directly, no HTTP.
            resp = HandleLocateResp(
                handle_id=payload.handle_id,
                node_id=handle.node_id,
                local_path=handle.path,
                storage=handle.storage,
            )
        else:
            producer = registry.get_session(handle.node_id)
            http_url: str | None = None
            if producer is not None and producer.advertised_url:
                sub = strip_workspace_prefix(producer, handle.path)
                http_url = producer.advertised_url.rstrip("/") + "/" + sub.lstrip("/")
            resp = HandleLocateResp(
                handle_id=payload.handle_id,
                node_id=handle.node_id,
                http_url=http_url,
                storage=handle.storage,
            )
        async with session.send_lock:
            await session.ws.send_text(encode("handle_locate_resp", resp, v=session.protocol_v))
        return

    log.debug("unhandled node frame", kind=kind)


# ---------------------------------------------------------------------------
# Frontend socket handler
# ---------------------------------------------------------------------------


async def _handle_frontend_socket(app: FastAPI, ws: WebSocket) -> None:
    hub: FrontendHub = app.state.hub
    registry: NodeRegistry = app.state.registry

    sub = hub.add(ws)

    # Send an initial snapshot so a fresh browser sees current nodes.
    for session in registry.all_sessions():
        try:
            sub.queue.put_nowait(_compact_node_online_frame(session))
        except asyncio.QueueFull:  # pragma: no cover
            break

    pump_task = asyncio.create_task(hub.pump(sub))
    try:
        while True:
            raw = await ws.receive_text()
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if frame.get("kind") != "workflow_edit":
                continue
            payload = frame.get("payload", frame)
            try:
                wid, base_rev, ops = payload["id"], payload["base_rev"], payload["ops"]
                if (
                    not isinstance(wid, str)
                    or type(base_rev) is not int
                    or not isinstance(ops, list)
                ):
                    raise ValueError("workflow_edit requires id, integer base_rev and ops array")
                accepted, document, rev, error = await app.state.workflow_files.edit(
                    wid, base_rev, ops
                )
                metadata = await app.state.workflow_files.metadata(wid)
                metadata.pop("id", None)
                metadata.pop("rev", None)
                changed = encode(
                    "workflow_changed",
                    WorkflowChanged(
                        id=wid,
                        rev=rev,
                        name=document.name,
                        graph=document.graph.model_dump(mode="json", exclude_none=True),
                        rejected=not accepted,
                        error=error,
                        request_id=payload.get("request_id"),
                        **metadata,
                    ),
                )
                if accepted:
                    hub.broadcast(changed)
                else:
                    sub.queue.put_nowait(changed)
            except FileNotFoundError:
                sub.queue.put_nowait(
                    encode(
                        "workflow_changed",
                        WorkflowChanged(
                            id=payload.get("id", ""),
                            rev=0,
                            name="",
                            graph={},
                            missing=True,
                            rejected=True,
                            error="workflow file missing",
                            request_id=payload.get("request_id"),
                        ),
                    )
                )
            except (KeyError, ValueError) as exc:
                sub.queue.put_nowait(
                    encode(
                        "workflow_changed",
                        WorkflowChanged(
                            id=payload.get("id", ""),
                            rev=0,
                            name="",
                            graph={},
                            rejected=True,
                            error=str(exc),
                            request_id=payload.get("request_id"),
                        ),
                    )
                )
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("frontend socket error", error=str(exc))
    finally:
        pump_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump_task
        hub.remove(sub)


# ---------------------------------------------------------------------------
# Heartbeat sweeper
# ---------------------------------------------------------------------------


async def _heartbeat_sweeper(app: FastAPI) -> None:
    """Every few seconds, kick any node that hasn't sent a heartbeat in time."""

    registry: NodeRegistry = app.state.registry
    hub: FrontendHub = app.state.hub

    while True:
        await asyncio.sleep(HEARTBEAT_SWEEP_INTERVAL)
        now = time.time()
        for session in list(registry.all_sessions()):
            if now - session.last_heartbeat_ts > HEARTBEAT_DEAD_SECONDS:
                log.info("node heartbeat timeout", node_id=session.node_id)
                await registry.mark_offline(session.node_id)
                hub.broadcast(
                    encode(
                        "node_offline",
                        NodeOffline(node_id=session.node_id, reason="heartbeat_timeout"),
                        v=session.protocol_v,
                    )
                )
                with contextlib.suppress(Exception):
                    await session.ws.close()


async def _orphan_finalizer(app: FastAPI) -> None:
    """Periodically finalise stale ``orphaned`` rows to ``interrupted``.

    Startup marks previously-in-flight rows ``orphaned`` (recoverable);
    the register handler hoists any the reconnecting node still claims
    back to ``running``. Whatever's left after ``ORPHAN_GRACE_S`` of
    sitting in ``orphaned`` really is lost — the owner didn't come
    back, or came back but didn't claim it — and gets finalised here
    so the UI stops showing eternal-blue-orphan dots.

    Held off entirely for the first ``ORPHAN_GRACE_S`` seconds after
    gateway startup so the initial reconnect wave (which may span
    tens of seconds when several nodes are involved) isn't raced by
    the sweeper. Currently-connected nodes are excluded from the
    sweep so a slow reconcile in ``_handle_node_socket`` can't be
    outrun by the sweeper's SQL update.
    """

    hub: FrontendHub = app.state.hub
    store: JobsStore = app.state.jobs_store
    registry: NodeRegistry = app.state.registry
    db = app.state.db

    while True:
        await asyncio.sleep(ORPHAN_FINALIZER_INTERVAL_S)

        now = time.time()
        started_ts = getattr(app.state, "gateway_started_ts", now)
        if now - started_ts < ORPHAN_GRACE_S:
            # Still in the post-startup grace window; nodes are
            # likely still reconnecting. Leave orphans as-is.
            continue

        cutoff = now - ORPHAN_GRACE_S
        connected_node_ids = {s.node_id for s in registry.all_sessions()}
        try:
            finalized = await finalize_stale_orphaned_jobs(
                db, cutoff_ts=cutoff, exclude_node_ids=connected_node_ids
            )
        except Exception as exc:
            log.warning("orphan finaliser failed", error=str(exc))
            continue

        if not finalized:
            continue

        log.info(
            "orphan finaliser flipped rows to interrupted",
            count=len(finalized),
            grace_s=ORPHAN_GRACE_S,
        )
        # Broadcast a job_update for each so frontends can flip the
        # dot without a page refresh. We refetch to get the post-
        # update state; a missing job (e.g. deleted meanwhile) is
        # silently skipped.
        for job_id in finalized:
            job = await store.get(job_id)
            if job is None:
                continue
            _push_job_update(hub, job)
        for child in await store.terminalize_pending_children_of_terminal_parents(finalized):
            _push_job_update(hub, child)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _output_handles_by_port(book: HandleBook, job_id: str) -> dict[str, str]:
    """Return every registered *output* handle for one producing job."""

    return {
        handle.output_port_name: handle.handle_id
        for handle in await book.list_by_job(job_id)
        if handle.output_port_name
    }


def _job_to_json(job: Job, *, output_handles: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "workflow_id": job.workflow_id,
        "snapshot_id": job.snapshot_id,
        "node_id": job.node_id,
        "graph_node_id": job.graph_node_id,
        "algorithm_name": job.algorithm_name,
        "algorithm_version": job.algorithm_version,
        "params": job.params,
        "input_handles": job.input_handles,
        "output_handles": output_handles or {},
        "state": job.state.value,
        "progress": (
            {"current": job.progress_current, "total": job.progress_total}
            if job.progress_current is not None
            else None
        ),
        "fail_reason": job.fail_reason.value if job.fail_reason else None,
        "fail_exit_code": job.fail_exit_code,
        "fail_message": job.fail_message,
        "created_ts": job.created_ts,
        "updated_ts": job.updated_ts,
        "parent_job_id": job.parent_job_id,
        "shard_element_id": job.shard_element_id,
        "shard_element_ids": job.shard_element_ids,
        "started_ts": job.started_ts,
        "expected_shards": job.expected_shards,
    }


# States a cancel is legally allowed to target. Superset of
# :data:`snapshot_delete._LIVE_JOB_STATES` by one: an ``orphaned`` job
# (WS session dropped, subprocess *may* still be alive on the node) is
# also a valid cancel target — the node reconciler resolves the actual
# process fate when it reconnects.
_LIVE_JOB_STATES: tuple[str, ...] = ("pending", "assigned", "running", "orphaned")


async def _cancel_one_job(
    registry: NodeRegistry,
    store: JobsStore,
    hub: FrontendHub,
    job: Job,
) -> dict[str, Any]:
    """Transition one job to CANCELLED + best-effort signal its node.

    Idempotent — a job already in a terminal state returns ``already_terminal=True``
    with its current state, no error. A live PENDING row without a
    ``node_id`` yet (dispatched but pre-assign) still gets its DB row
    flipped so the DAG loop's ``_await_job_terminal`` unblocks; there's
    no node to signal in that window.

    Returns ``{"state": ..., "already_terminal": bool}``.
    """

    from hololab.protocol import JobCancel

    if not JobStateMachine.can_transition(job.state, JobState.CANCELLED):
        # Terminal — treat as no-op. Snapshot-delete-style graceful idempotency.
        return {"state": job.state.value, "already_terminal": True}

    if job.node_id is not None:
        session = registry.get_session(job.node_id)
        if session is not None:
            frame = encode("job_cancel", JobCancel(job_id=job.job_id), v=session.protocol_v)
            async with session.send_lock:
                await session.ws.send_text(frame)

    new_job = JobStateMachine.transition(
        job, JobState.CANCELLED, fail_reason=JobFailReason.CANCELLED
    )
    kind, payload = event_from_transition(job, new_job)
    await store.update(new_job, kind, payload)
    _push_job_update(hub, new_job)
    return {"state": new_job.state.value, "already_terminal": False}


async def _cascade_cancel_shards(
    registry: NodeRegistry,
    store: JobsStore,
    hub: FrontendHub,
    parent: Job,
) -> list[str]:
    """If ``parent`` is a fan-out coordinator, cancel every live shard.

    A fan-out coordinator is a job with any rows in ``jobs.parent_job_id
    = self.job_id``. The parent itself never runs a subprocess — it just
    orchestrates the shard pool. Cancelling only the parent row would
    leave live shards behind. See ``execution._execute_fanout_body``.

    Sibling branches (other graph nodes in the same snapshot) are
    unaffected. Downstream jobs of the parent do not exist yet — the
    ``run_snapshot`` loop only creates them after the parent hits DONE.
    """

    shards = await store.list_shards_of(parent.job_id)
    cascaded: list[str] = []
    for shard in shards:
        if shard.state.value not in _LIVE_JOB_STATES:
            continue
        result = await _cancel_one_job(registry, store, hub, shard)
        if not result["already_terminal"]:
            cascaded.append(shard.job_id)
    return cascaded


async def _cancel_many_by_rows(
    registry: NodeRegistry,
    store: JobsStore,
    hub: FrontendHub,
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Cancel a list of live-job rows. De-duplicates via a seen-set so a
    parent + its shards handed in together don't get signalled twice.
    """

    cancelled: list[str] = []
    seen: set[str] = set()
    for r in rows:
        job_id = r["job_id"]
        if job_id in seen:
            continue
        seen.add(job_id)
        job = await store.get(job_id)
        if job is None:
            continue
        result = await _cancel_one_job(registry, store, hub, job)
        if result["already_terminal"]:
            continue
        cancelled.append(job_id)
        for shard_id in await _cascade_cancel_shards(registry, store, hub, job):
            if shard_id not in seen:
                seen.add(shard_id)
                cancelled.append(shard_id)
    return {"cancelled": cancelled, "count": len(cancelled)}


async def _reconcile_orphaned_on_register(
    store: JobsStore,
    hub: FrontendHub,
    session: Any,
    running_jobs: list[str],
) -> None:
    """Match a reconnecting node's live jobs against DB-side orphans.

    Called from ``_handle_node_socket`` right after ``register_ok`` and
    the ``node_online`` broadcast. For every orphaned row that names
    this node as its owner:

    * If the node still lists the job in ``running_jobs`` → transition
      ``orphaned → running``. The subprocess survived the gateway
      restart; progress + log frames will resume normally, and the
      terminal ``job_done`` / ``job_fail`` frame is legal from
      ``running`` per the state machine.
    * If the node does NOT list it → the node's daemon either
      restarted itself (self._jobs is empty) or the task cleaned up
      normally during our downtime. Either way the terminal frame
      was lost and we cannot resume. Flip to ``interrupted`` so the
      UI stops showing a phantom "running" dot.

    Broadcasts one ``job_update`` per transition so frontends can
    react without polling.
    """

    from hololab.gateway.jobs import (
        IllegalTransition,
        JobState,
        JobStateMachine,
        event_from_transition,
    )

    orphans = await store.list_orphaned_for_node(session.node_id)
    if not orphans:
        return

    claimed = set(running_jobs or ())
    hoisted = 0
    finalised = 0
    terminal_parent_ids: list[str] = []
    for job in orphans:
        target = JobState.RUNNING if job.job_id in claimed else JobState.INTERRUPTED
        try:
            new = JobStateMachine.transition(job, target)
        except IllegalTransition as exc:
            # Terminal state races (e.g. cancel landed between
            # startup-orphan and register) — log and skip; the DB
            # already reflects the authoritative outcome.
            log.info(
                "reconcile skipped by state machine",
                job_id=job.job_id,
                from_state=job.state.value,
                to_state=target.value,
                reason=str(exc),
            )
            continue
        kind_ev, ev_payload = event_from_transition(job, new)
        await store.update(new, kind_ev, ev_payload)
        _push_job_update(hub, new)
        if target is JobState.RUNNING:
            hoisted += 1
        else:
            finalised += 1
            terminal_parent_ids.append(new.job_id)

    for child in await store.terminalize_pending_children_of_terminal_parents(terminal_parent_ids):
        _push_job_update(hub, child)

    if hoisted or finalised:
        log.info(
            "reconciled orphaned jobs at register time",
            node_id=session.node_id,
            hoisted_to_running=hoisted,
            finalised_to_interrupted=finalised,
            total_orphans=len(orphans),
        )


def _push_job_update(
    hub: FrontendHub,
    job: Job,
    *,
    output_handles: dict[str, str] | None = None,
) -> None:
    """Broadcast a compact ``job_update`` frame to all frontends.

    Callers that transition a job to ``done`` may pre-fetch its output
    handles and pass them in — the frontend uses this to open the node's
    preview drawer without a follow-up REST call.
    """

    update = JobUpdate(
        job_id=job.job_id,
        state=job.state.value,
        workflow_id=job.workflow_id,
        algorithm_name=job.algorithm_name,
        algorithm_version=job.algorithm_version,
        graph_node_id=job.graph_node_id,
        snapshot_id=job.snapshot_id,
        case_id=hub.case_snapshots.get(job.snapshot_id) if job.snapshot_id else None,
        output_handles=output_handles,
        started_ts=job.started_ts,
        parent_job_id=job.parent_job_id,
        shard_element_id=job.shard_element_id,
        shard_element_ids=job.shard_element_ids,
        expected_shards=job.expected_shards,
        progress=(
            JobProgress(
                job_id=job.job_id,
                current=job.progress_current or 0,
                total=job.progress_total or 0,
            )
            if job.progress_current is not None
            else None
        ),
        fail=(
            JobFail(
                job_id=job.job_id,
                reason=job.fail_reason,
                exit_code=job.fail_exit_code,
                message=job.fail_message,
            )
            if job.fail_reason
            else None
        ),
    )
    hub.broadcast(encode("job_update", update))
    for observer in getattr(hub, "_job_observers", ()):
        with contextlib.suppress(Exception):
            observer(job.job_id, job.state.value)


# ----------------------------------------------------------------------------
# The ``JSONResponse`` re-export makes it easier to mock in tests.
# ----------------------------------------------------------------------------
__all__ = ["JSONResponse", "create_app"]
