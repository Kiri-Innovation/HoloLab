"""Local read-only file server for previews and cross-node handle transfers.

The gateway reverse-proxies to this. Bind ``127.0.0.1`` by default; set
``advertised_url`` in node config only when a distinct interface exists.

Directory transfers use ``?archive=tar`` — the whole subtree is packed on the
fly into an uncompressed tar stream. The consumer (see
``hololab.node.runtime._fetch_remote_handle``) untars into its own workspace.
This is how the "storage form is a system detail, not a user concern"
guarantee is kept even across two machines.

Video thumbnails use ``GET /_thumb/{W}x{H}/{sub:path}`` — the node shells out
to ffmpeg to extract one frame at display size, caches the JPEG under
``{workspace_root}/.hololab-thumbs/``, and streams it back. This keeps the
gateway off the byte-hot-path for grid previews of directories that contain
many videos (a 20-video grid moves ~600 KiB of JPEG, not 2 GiB of video).

Video *proxy playback* uses ``GET /_preview/{W}x{H}/{sub:path}?fps=N`` — same
shape as ``/_thumb``, but the response is a small H.264-baseline MP4 that the
frontend can stream inside a ``<video>`` for grid tiles without decoding the
full-res source. That matters when a builtin/video-array-source drawer paints 21x
2.7K/30fps clips: 21 concurrent HW decoders is not something any browser
delivers on. Cached under ``{workspace_root}/.hololab-previews/``; see
``docs/video-preview-transcoding.md`` for the rationale, cost model and
fallback plan.
"""

from __future__ import annotations

import asyncio
import email.utils
import glob
import hashlib
import io
import os
import shutil
import stat
import tarfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import anyio
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from PIL import Image

from hololab.logging import get_logger
from hololab.node.file_revalidation import prepare_file_revalidation
from hololab.package_identity import offered_identity, validate_identity

log = get_logger("node.fileserver")

# Cap in-memory tarball size for the streaming path. Above this we fall back
# to a spooled temporary file so a huge directory doesn't OOM the node.
_INMEM_TAR_LIMIT_BYTES = 32 * 1024 * 1024  # 32 MiB

# Thumbnail size guardrails — the frontend renders at ~320x180 today. Cap
# generously to catch any future retina/hi-dpi bumps but refuse absurd
# values so a mistyped URL can't burn ffmpeg on a 4K decode.
_THUMB_MAX_DIM = 1024
_THUMB_CACHE_DIRNAME = ".hololab-thumbs"
_THUMB_VERSION = "alpha-checker-even-v2"

# Extensions ``_thumb_response`` treats as still images: ffmpeg is called
# **without** ``-ss`` because a still image's demuxer reports duration 0,
# so seeking to any positive offset (or even 0) lands past the single
# available frame and yields an empty output file. Anything not on this
# list is assumed to be a video and keeps the seek-based path.
_STILL_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"})

# Preview MP4 (low-res proxy for grid tiles). Same dim guardrail as
# thumbs; also cap frame-rate so a mistyped URL can't ask for 240 fps
# transcoding of a 20-minute clip.
_PREVIEW_MAX_DIM = 1024
_PREVIEW_MAX_FPS = 60
_PREVIEW_CACHE_DIRNAME = ".hololab-previews"
_PREVIEW_VERSION = "v3-contain-even"

# Cap concurrent ffmpeg transcodes across the whole process. Each
# transcode is a short-lived CPU burn (single-digit seconds for a 10s
# 2.7K clip → 320x180 with ultrafast preset); allowing all 21 tiles in a
# grid to spawn ffmpeg at once would just thrash. Four keeps the CPU
# usefully busy without pegging the box.
_PREVIEW_TRANSCODE_CONCURRENCY = 4
_preview_semaphore: asyncio.Semaphore | None = None

# Same idea for /_thumb: without a cap, a browser refresh that fans out
# 200 thumbnail requests spawned ~30 concurrent ffmpeg processes and
# pushed /api latency from ~5 ms to ~400 ms (measured on the actual
# workspace). Keeping the ceiling at 4 makes cache misses linearise
# behind CPU rather than trampling every other request. Cache hits
# never take the semaphore — they short-circuit above (see
# ``_thumb_response``).
_THUMB_EXTRACT_CONCURRENCY = 4
_thumb_semaphore: asyncio.Semaphore | None = None

# Browser cache TTL for thumb responses. Short enough that a
# regenerated source video (mtime change) still refreshes visibly
# within a minute even though the *URL* doesn't carry mtime, long
# enough that hammering F5 costs zero server work. The ETag/304 path
# handles the > TTL revalidation case.
_THUMB_CLIENT_CACHE_SECONDS = 60
_PREVIEW_CLIENT_CACHE_SECONDS = 300


def _get_preview_semaphore() -> asyncio.Semaphore:
    """Lazily allocate the transcode semaphore so it binds to the
    running loop at first use rather than at import.
    """

    global _preview_semaphore
    if _preview_semaphore is None:
        _preview_semaphore = asyncio.Semaphore(_PREVIEW_TRANSCODE_CONCURRENCY)
    return _preview_semaphore


def _get_thumb_semaphore() -> asyncio.Semaphore:
    """Lazily allocate the thumb-extract semaphore (same pattern as
    :func:`_get_preview_semaphore`).
    """

    global _thumb_semaphore
    if _thumb_semaphore is None:
        _thumb_semaphore = asyncio.Semaphore(_THUMB_EXTRACT_CONCURRENCY)
    return _thumb_semaphore


def _cache_headers(*, max_age: int, etag: str, mtime_ns: int) -> dict[str, str]:
    """Return the header set for cached preview / thumb responses.

    ``Cache-Control`` lets the browser reuse a same-URL image on
    refresh for ``max_age`` seconds with zero server touch (this is
    the single biggest lever for the "F5 blows everything up"
    complaint). After that the browser revalidates with
    ``If-None-Match`` / ``If-Modified-Since`` and we return 304
    without spawning ffmpeg — see ``_conditional_304``.
    """

    return {
        "Cache-Control": f"public, max-age={max_age}",
        "ETag": f'"{etag}"',
        "Last-Modified": email.utils.formatdate(mtime_ns / 1_000_000_000, usegmt=True),
    }


def _conditional_304(
    *,
    etag: str,
    mtime_ns: int,
    if_none_match: str | None,
    if_modified_since: str | None,
) -> Response | None:
    """If the client already holds a fresh copy, return a 304 short-circuit.

    Cheap check-then-skip: we compute the digest / mtime for the cache
    lookup anyway, so serving the 304 path is essentially free. The
    frontend refreshes hundreds of same-URL thumbs on reload — a
    single request each returning 304 keeps ffmpeg off the CPU
    entirely on the hot path.
    """

    quoted = f'"{etag}"'
    if if_none_match:
        # Standard says the client MAY send comma-separated ETags. We
        # accept an exact match on any of them.
        for tag in (t.strip() for t in if_none_match.split(",")):
            if tag == quoted or tag == "*":
                return Response(
                    status_code=304,
                    headers={"ETag": quoted},
                )
    if if_modified_since:
        try:
            since = email.utils.parsedate_to_datetime(if_modified_since).timestamp()
        except (TypeError, ValueError):
            since = None
        # Truncate to whole seconds — HTTP dates have 1s resolution
        # and we don't want a spurious miss on the sub-second tail.
        if since is not None and mtime_ns // 1_000_000_000 <= int(since):
            return Response(
                status_code=304,
                headers={"ETag": quoted},
            )
    return None


class _OpenedFileResponse(FileResponse):
    """Frame a response from one open file, even if its path is replaced.

    FileResponse normally stats a path, then opens it again and reads to EOF.
    Training artifacts may grow between those operations (or while streaming).
    Pin the inode before computing headers and cap full GETs at that fd's size.
    Range parsing/framing remains Starlette's, using the same pinned descriptor.
    This is not a snapshot of in-place overwrites/truncations: premature EOF is
    an error, never padded or silently reported as a successful transfer.
    """

    def __init__(self, *args, private_revalidation=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.private_revalidation = private_revalidation

    async def __call__(self, scope, receive, send):
        file = await anyio.open_file(self.path, mode="rb")
        try:
            self.stat_result = await anyio.to_thread.run_sync(os.fstat, file.fileno())
            if not stat.S_ISREG(self.stat_result.st_mode):
                raise RuntimeError(f"File at path {self.path} is not a file.")
            self.set_stat_headers(self.stat_result)
            self.headers["content-length"] = str(self.stat_result.st_size)
            self._file = file
            if self.private_revalidation:
                from starlette.datastructures import Headers

                incoming = Headers(scope=scope)
                # List-valued conditions may arrive as repeated field lines.
                conditions = Headers({name: ", ".join(incoming.getlist(name)) for name in incoming})
                status, range_ok = prepare_file_revalidation(
                    self.stat_result, conditions, self.headers
                )
                if status is not None:
                    headers = {
                        name: self.headers[name]
                        for name in ("etag", "last-modified", "cache-control", "vary")
                    }
                    await Response(status_code=status, headers=headers)(scope, receive, send)
                    return
                # Range applies to GET only. A weak If-Range must not cause a
                # partial response, even when its text equals our weak ETag.
                requested_range = conditions.get("range", "")
                unknown_unit = (
                    "=" in requested_range and requested_range.split("=", 1)[0] != "bytes"
                )
                if not range_ok or unknown_unit or scope["method"] == "HEAD":
                    scope = {
                        **scope,
                        "headers": [
                            (k, v)
                            for k, v in scope["headers"]
                            if k.lower() not in (b"range", b"if-range")
                        ],
                    }
            # Path-based sendfile would reopen the name and lose inode pinning.
            scope = {
                **scope,
                "extensions": {
                    k: v
                    for k, v in scope.get("extensions", {}).items()
                    if k != "http.response.pathsend"
                },
            }
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await file.aclose()

    @asynccontextmanager
    async def _open_file(self):
        yield self._file

    async def _send_range(self, send, start, end):
        await self._file.seek(start)
        while start < end:
            chunk = await self._file.read(min(self.chunk_size, end - start))
            if not chunk:
                raise RuntimeError(f"File at path {self.path} is shorter than expected.")
            start += len(chunk)
            await send({"type": "http.response.body", "body": chunk, "more_body": True})

    async def _handle_single_range(self, send, start, end, file_size, send_header_only):
        # Some supported Starlette versions reopen self.path in these methods;
        # override them so validators and ALL bodies use the pinned descriptor.
        headers = dict(self.headers)
        headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        headers["content-length"] = str(end - start)
        await send(
            {
                "type": "http.response.start",
                "status": 206,
                "headers": [(k.encode(), v.encode("latin-1")) for k, v in headers.items()],
            }
        )
        if not send_header_only:
            await self._send_range(send, start, end)
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _handle_multiple_ranges(self, send, ranges, file_size, send_header_only):
        boundary = os.urandom(13).hex()
        length, part_header = self.generate_multipart(
            ranges, boundary, file_size, self.headers["content-type"]
        )
        headers = dict(self.headers)
        headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        headers["content-length"] = str(length)
        await send(
            {
                "type": "http.response.start",
                "status": 206,
                "headers": [(k.encode(), v.encode("latin-1")) for k, v in headers.items()],
            }
        )
        if not send_header_only:
            for start, end in ranges:
                await send(
                    {
                        "type": "http.response.body",
                        "body": part_header(start, end),
                        "more_body": True,
                    }
                )
                await self._send_range(send, start, end)
                await send({"type": "http.response.body", "body": b"\r\n", "more_body": True})
            await send(
                {
                    "type": "http.response.body",
                    "body": f"--{boundary}--".encode(),
                    "more_body": True,
                }
            )
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _handle_simple(self, send, send_header_only, send_pathsend):
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        remaining = 0 if send_header_only else self.stat_result.st_size
        while remaining:
            chunk = await self._file.read(min(self.chunk_size, remaining))
            if not chunk:
                raise RuntimeError(f"File at path {self.path} is shorter than expected.")
            remaining -= len(chunk)
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})


def create_fileserver_app(
    *,
    workspace_root: Path,
    library_root: Path | None = None,
    library_token_provider=None,
    legacy_workspace_roots: list[Path] | None = None,
    pack_dirs: list[Path] | None = None,
) -> FastAPI:
    """Build a small FastAPI app that serves files under one or more roots.

    - ``GET /{sub}``                — returns the file at that path.
    - ``GET /{sub}?archive=tar``    — treats ``{sub}`` as a directory and
      returns an uncompressed tarball of its contents (member paths are
      relative to the directory, so extracting reconstructs the tree).

    Both variants enforce a per-root path-traversal guard: the resolved
    target must lie under ONE of the configured roots.

    When ``legacy_workspace_roots`` is supplied, the roots are tried in
    order (primary first, then legacy in list order) and the first root
    where the target exists wins. New writes always land under
    ``workspace_root`` — the extra roots exist so old artifacts stay
    resolvable through the preview proxy after a relocation.
    """

    viewer_pack_dirs = list(pack_dirs or [])
    candidates = []

    async def refresh_pack_assets():
        from hololab.node.packs import scan_multi_packs

        nonlocal candidates
        try:
            candidates = await asyncio.to_thread(scan_multi_packs, viewer_pack_dirs)
        except Exception as exc:
            log.warning("pack asset inventory refresh failed", error=str(exc))

    async def watch_pack_assets(roots):
        from hololab.pack_install import RECEIPT
        from hololab.watch_utils import resilient_awatch

        def resolve_roots():
            return [root for root in roots if root.is_dir()]

        # Reconcile once after the watcher has attached, including edits
        # between the initial scan and watcher startup.
        initial = True

        async def reconcile_after_recovery():
            nonlocal initial
            await refresh_pack_assets()
            initial = False

        async for changes in resilient_awatch(
            resolve_roots,
            name="pack asset watcher",
            poll_delay_ms=2500,
            on_recovered=reconcile_after_recovery,
            step=250,
            rust_timeout=1000,
            yield_on_timeout=True,
        ):
            if initial or any(
                Path(path).suffix in (".yaml", ".yml")
                or Path(path).name == RECEIPT
                or not Path(path).is_file()
                for _, path in changes
            ):
                await refresh_pack_assets()
            initial = False

    @asynccontextmanager
    async def lifespan(_app):
        if viewer_pack_dirs:
            await refresh_pack_assets()
        roots = {
            source if source.is_dir() else source.parent
            for source in viewer_pack_dirs
            if not source.is_symlink() and source.parent.is_dir()
        }
        task = asyncio.create_task(watch_pack_assets(sorted(roots))) if roots else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="HoloLab Node FileServer", lifespan=lifespan)
    from hololab.node.library_server import mount_library_reads

    mount_library_reads(app, library_root, library_token_provider)
    primary = workspace_root.resolve()
    legacy = [p.resolve() for p in (legacy_workspace_roots or [])]
    all_roots: list[Path] = [primary, *legacy]

    @app.get("/_pack/{name}/{version}/{asset:path}", response_model=None)
    async def _pack_asset(name: str, version: str, asset: str):
        """Serve a viewer asset using the current pack discovery snapshot."""
        inventory = candidates
        try:
            validate_identity(name, version)
            wire_name, wire_version = offered_identity(
                [p.manifest for p in inventory], name, version
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=409 if "ambiguous" in str(exc) else 404, detail=str(exc)
            ) from exc
        pack = next(
            (
                p
                for p in inventory
                if (p.manifest.name, p.manifest.version) == (wire_name, wire_version)
            ),
            None,
        )
        if pack is None:
            raise HTTPException(status_code=404, detail="pack not found")
        candidate = Path(os.path.normpath(os.path.join(str(pack.package_root), asset)))
        try:
            candidate.relative_to(pack.package_root)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="path outside pack") from exc
        if not candidate.is_file():
            raise HTTPException(status_code=404, detail="viewer asset not found")
        return _OpenedFileResponse(candidate)

    @app.get("/_scoped_pack/{scope}/{name}/{version}/{asset:path}", response_model=None)
    async def _scoped_pack_asset(scope: str, name: str, version: str, asset: str):
        return await _pack_asset(f"{scope}/{name}", version, asset)

    def _resolve_under_any(sub: str) -> Path | None:
        """Return the first root where ``sub`` maps to an existing target.

        Traversal-safe: for each candidate root we compose ``root / sub``
        and normalise **lexically** (``os.path.normpath``) so ``..``
        collapses without chasing symlinks. The composed path must stay
        under the root; if it does, the file is served as-is and
        ``FileResponse`` follows any symlink at serve time.

        We deliberately do NOT ``.resolve()`` before the traversal check
        because packs may legitimately drop symlinks into their outputs
        that point outside the workspace (``builtin/single-video-source``
        symlinks the user's source video into ``videos_dir/input.<ext>``,
        for example). The trust model already assumes packs run with the
        same privileges as the file server, so a pack that writes a
        symlink can only expose files it could already read itself — no
        privilege escalation. ``..`` in the URL is still refused because
        it changes the *lexical* placement above the root.

        Absent under all roots → returns ``None`` (caller renders 404).
        """

        for root in all_roots:
            composed = Path(os.path.normpath(os.path.join(str(root), sub)))
            try:
                composed.relative_to(root)
            except ValueError:
                # Lexical ``..`` escape against this specific root — try next.
                continue
            # ``exists`` follows symlinks; ``is_symlink`` catches broken
            # links so the caller can still surface a 404 at read time
            # rather than us silently pretending the entry is missing.
            if composed.exists() or composed.is_symlink():
                return composed
        return None

    def _forbidden_across_all_roots(sub: str) -> bool:
        """True iff ``sub`` escapes EVERY configured root — 403 territory.

        Distinguishes "path exists under some root, target missing" (→404)
        from "path traversal against all roots" (→403). Empty roots list
        (shouldn't happen — primary is always present) counts as forbidden.
        """

        if not all_roots:
            return True
        for root in all_roots:
            composed = Path(os.path.normpath(os.path.join(str(root), sub)))
            try:
                composed.relative_to(root)
            except ValueError:
                continue
            return False  # at least one root accepts this sub-path
        return True

    from hololab.node.format_preview import mount_format_previews

    mount_format_previews(app, _resolve_under_any)

    # Thumbnail endpoint. Declared before the catch-all so FastAPI's route
    # matcher picks the specific ``/_thumb/…`` prefix first.
    #
    # URL: ``GET /_thumb/{W}x{H}/{sub:path}[?at=SECONDS]``
    # Emits: image/jpeg of the frame at ``?at`` (default 1.0s), resized to
    # fit within WxH (aspect-preserving letterbox via ffmpeg's ``scale``
    # filter). Cached under ``{primary_root}/{_THUMB_CACHE_DIRNAME}/`` keyed
    # by (source path, mtime, W, H, at) so mutating a video invalidates the
    # thumb.
    @app.get("/_thumb/{dims}/{sub:path}", response_model=None)
    async def _thumb(
        dims: str,
        sub: str,
        at: float = Query(default=1.0, ge=0.0, le=3600.0),
        unpadded: bool = Query(default=False),
        if_none_match: str | None = Header(default=None, alias="if-none-match"),
        if_modified_since: str | None = Header(default=None, alias="if-modified-since"),
    ):
        from hololab.artifact_migration_files import freeze_marker

        if any(freeze_marker(root).exists() for root in all_roots):
            raise HTTPException(
                status_code=503, detail="Preview generation is frozen for artifact migration"
            )
        try:
            width, height = _parse_thumb_dims(dims)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if _forbidden_across_all_roots(sub):
            raise HTTPException(status_code=403, detail="path outside workspace")
        target = _resolve_under_any(sub)
        if target is None:
            raise HTTPException(status_code=404, detail="video not found")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="not a file")

        return await _thumb_response(
            target,
            width,
            height,
            at,
            cache_root=primary,
            unpadded=unpadded,
            if_none_match=if_none_match,
            if_modified_since=if_modified_since,
        )

    # Video-preview endpoint. Same shape as ``/_thumb`` but returns a
    # small H.264-baseline MP4 that the frontend can stream inside a
    # ``<video>`` for grid tiles without decoding the 2.7K source. See
    # module docstring + ``docs/video-preview-transcoding.md`` for the
    # rationale.
    #
    # URL: ``GET /_preview/{W}x{H}/{sub:path}[?fps=N]``
    # Emits: video/mp4 with ``+faststart`` (moov box up front).
    # Cached under ``{primary_root}/{_PREVIEW_CACHE_DIRNAME}/`` keyed by
    # (source path, mtime, W, H, fps).
    @app.get("/_preview/{dims}/{sub:path}", response_model=None)
    async def _preview(
        dims: str,
        sub: str,
        fps: int = Query(default=15, ge=1, le=_PREVIEW_MAX_FPS),
        if_none_match: str | None = Header(default=None, alias="if-none-match"),
        if_modified_since: str | None = Header(default=None, alias="if-modified-since"),
    ):
        from hololab.artifact_migration_files import freeze_marker

        if any(freeze_marker(root).exists() for root in all_roots):
            raise HTTPException(
                status_code=503, detail="Preview generation is frozen for artifact migration"
            )
        try:
            width, height = _parse_preview_dims(dims)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if _forbidden_across_all_roots(sub):
            raise HTTPException(status_code=403, detail="path outside workspace")
        target = _resolve_under_any(sub)
        if target is None:
            raise HTTPException(status_code=404, detail="video not found")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="not a file")

        return await _preview_response(
            target,
            width,
            height,
            fps,
            cache_root=primary,
            if_none_match=if_none_match,
            if_modified_since=if_modified_since,
        )

    @app.get("/_glob", response_model=None)
    async def _glob(base: str = Query(...), pattern: str = Query(...)):
        """List completed viewer files below one workspace directory.

        This is deliberately relative-only: a pack viewer can rediscover
        files after a browser reload, but cannot use this convenience route
        to escape the same workspace boundary enforced by ``/_get``.
        """
        if not base or not pattern or Path(base).is_absolute() or Path(pattern).is_absolute():
            raise HTTPException(status_code=403, detail="glob path outside workspace")
        if ".." in Path(base).parts or ".." in Path(pattern).parts:
            raise HTTPException(status_code=403, detail="glob path outside workspace")
        root = _resolve_under_any(base)
        if root is None or not root.is_dir():
            raise HTTPException(status_code=404, detail="base directory not found")
        matches: list[str] = []
        for raw in glob.glob(str(root / pattern)):
            candidate = Path(raw)
            try:
                relative = candidate.resolve().relative_to(root.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                matches.append(relative.as_posix())
        return {"files": sorted(matches)}

    # Response type is intentionally omitted from the annotation: FastAPI
    # can't build a schema from a union of Response subclasses (each has its
    # own body model), and we don't need OpenAPI for this internal endpoint.
    @app.api_route("/{sub:path}", methods=["GET", "HEAD"], response_model=None)
    async def _get(sub: str, request: Request, archive: str | None = Query(default=None)):
        if _forbidden_across_all_roots(sub):
            raise HTTPException(status_code=403, detail="path outside workspace")

        target = _resolve_under_any(sub)
        if target is None:
            raise HTTPException(status_code=404, detail="not found")

        if archive is not None:
            if request.method == "HEAD":
                # HEAD support is for raw files, not archive generation.
                raise HTTPException(status_code=405, detail="archive HEAD not supported")
            if archive != "tar":
                raise HTTPException(status_code=400, detail=f"unsupported archive={archive!r}")
            if not target.is_dir():
                raise HTTPException(status_code=404, detail="not a directory")
            return await _tar_response(target)

        if not target.is_file():
            raise HTTPException(status_code=404, detail="not a file")
        return _OpenedFileResponse(target, private_revalidation=True)

    return app


def _parse_thumb_dims(dims: str) -> tuple[int, int]:
    """Parse ``WxH`` — reject nonsense and outsized values.

    We refuse >``_THUMB_MAX_DIM`` on either axis so a mistyped URL can't
    stall ffmpeg on a 4K decode; the frontend never asks for anything
    larger than ~320x180.
    """

    if "x" not in dims:
        raise ValueError(f"invalid thumb dims {dims!r} (expected WxH)")
    w_s, h_s = dims.split("x", 1)
    try:
        w = int(w_s)
        h = int(h_s)
    except ValueError as exc:
        raise ValueError(f"invalid thumb dims {dims!r}: not integers") from exc
    if w <= 0 or h <= 0 or w > _THUMB_MAX_DIM or h > _THUMB_MAX_DIM:
        raise ValueError(f"invalid thumb dims {w}x{h}: must be 1..{_THUMB_MAX_DIM} on each axis")
    return w, h


def _image_has_transparency(path: Path) -> bool:
    """Decode only potential alpha images, including palette/tRNS transparency.

    Called off the event loop, under the thumbnail semaphore on cache misses.
    Fully opaque RGBA must retain the original ffmpeg path too.
    """
    try:
        with Image.open(path) as image:
            if "A" not in image.getbands() and "transparency" not in image.info:
                return False
            return image.convert("RGBA").getchannel("A").getextrema()[0] < 255
    except (OSError, ValueError):
        # Let ffmpeg retain its existing decoder/error handling for images
        # Pillow cannot inspect, rather than breaking formerly valid inputs.
        return False


def _alpha_thumbnail_filter(vf: str) -> str:
    """Flatten alpha onto 8px neutral-grey squares after scale, before pad.

    geq blends straight RGB with the checker using the decoded alpha, then
    makes the result opaque for JPEG. Keep any letterbox padding black.
    """
    scale, _, padding = vf.partition(",")
    # The unpadded caller already supplies the compatible second even-dimension
    # scale pass. Keep it in ``padding`` so alpha composition happens after
    # the aspect-preserving resize and before that final dimension adjustment.
    checker = "(216-40*mod(floor(X/8)+floor(Y/8),2))"
    channels = ":".join(
        f"{c}='{c}(X,Y)*alpha(X,Y)/255+{checker}*(1-alpha(X,Y)/255)'" for c in "rgb"
    )
    result = f"format=rgba,{scale},format=rgba,geq={channels}:a=255,format=rgb24"
    return f"{result},{padding}" if padding else result


def _even_contain_scale(width: int, height: int) -> str:
    """Fit inside a box, then round both dimensions down to an even value.

    ``force_divisible_by`` would express this in one modern ffmpeg ``scale``
    filter, but the A800's ffmpeg 4.2 does not implement that option.  A
    second scale filter uses expressions supported by the older release and
    preserves the yuv420p/H.264 requirement without relying on PATH's ffmpeg
    version.
    """

    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )


async def _thumb_response(
    video: Path,
    width: int,
    height: int,
    at: float,
    *,
    cache_root: Path,
    unpadded: bool = False,
    if_none_match: str | None = None,
    if_modified_since: str | None = None,
) -> Response:
    """Return a JPEG frame of ``video`` at ``at`` seconds, resized to fit
    ``width``x``height`` (aspect preserved, padded unless ``unpadded``).

    Transparent still images are flattened onto a checkerboard before JPEG.
    Caches results keyed by (render version, path, mtime_ns, w, h, at). Cache misses shell
    out to ffmpeg with ``-frames:v 1 -update 1`` to write exactly one JPEG,
    gated by :func:`_get_thumb_semaphore` so a page refresh that fans out
    N tiles doesn't spawn N processes at once. Missing ffmpeg → 501 so the
    frontend can degrade gracefully to a browser-side ``<video>`` poster.

    On a conditional refresh (browser sends ``If-None-Match`` /
    ``If-Modified-Since``) we short-circuit with 304 before touching the
    cache lookup — cheap and it's the difference between "F5 spam"
    costing a stat + hash and costing an ffmpeg spawn.
    """

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise HTTPException(status_code=501, detail="ffmpeg not available on this node")

    try:
        stat = video.stat()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"stat failed: {exc}") from exc

    is_still_image = video.suffix.lower() in _STILL_IMAGE_EXTS
    key_material = (
        f"{video.resolve()}|{stat.st_mtime_ns}|{width}x{height}|{at:.3f}|{_THUMB_VERSION}".encode()
    )
    if unpadded:
        key_material += b"|unpadded-v1"
    digest = hashlib.sha256(key_material).hexdigest()[:32]

    # Conditional-request short-circuit: the ETag is a pure function of
    # the cache key, so once the client has seen this JPEG once we can
    # answer 304 without touching disk.
    not_modified = _conditional_304(
        etag=digest,
        mtime_ns=stat.st_mtime_ns,
        if_none_match=if_none_match,
        # Source mtime cannot validate a changed still-image rendering.
        # ETag must also take precedence over If-Modified-Since.
        if_modified_since=None
        if (is_still_image or unpadded or if_none_match)
        else if_modified_since,
    )
    if not_modified is not None:
        return not_modified

    cache_dir = cache_root / _THUMB_CACHE_DIRNAME
    cache_path = cache_dir / f"{digest}.jpg"

    cache_headers = _cache_headers(
        max_age=_THUMB_CLIENT_CACHE_SECONDS,
        etag=digest,
        mtime_ns=stat.st_mtime_ns,
    )

    if cache_path.is_file() and cache_path.stat().st_size > 0:
        return _OpenedFileResponse(cache_path, media_type="image/jpeg", headers=cache_headers)

    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_suffix(".tmp.jpg")

    # ``scale=w:h:force_original_aspect_ratio=decrease`` shrinks the frame
    # to fit inside the box without stretching; ``pad`` letterboxes to
    # exactly WxH so the frontend can rely on the returned dims. ``ss``
    # before ``-i`` is the fast seek; the encoder cost dominates.
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    if unpadded:
        # Opt-in video posters match the natural-aspect proxy, without
        # changing the fixed-size thumbnails used by image viewers.  Keep
        # output dimensions even for JPEG/video decoder compatibility.
        vf = _even_contain_scale(width, height)
    # Still-image inputs (JPEG/PNG/…) MUST skip ``-ss``: their demuxer
    # reports duration 0, so any seek lands past the sole available frame
    # and ffmpeg silently writes zero bytes (rc=0, empty output → caller
    # 500s). Detect by extension since the fileserver already trusts
    # extensions elsewhere (thumb/preview endpoint fan-out). Videos keep
    # the seek-based path so /_thumb still costs only one decoded frame.
    cmd = [ffmpeg, "-nostdin", "-loglevel", "error"]
    if not is_still_image:
        cmd += ["-ss", f"{at:.3f}"]
    cmd += [
        "-i",
        str(video),
        "-frames:v",
        "1",
        "-vf",
        vf,
        "-q:v",
        "3",
        "-y",
        str(tmp_path),
    ]

    sem = _get_thumb_semaphore()
    async with sem:
        # Re-check the cache under the semaphore in case a peer request
        # already wrote it while we were waiting for our slot — the same
        # trick ``_preview_response`` uses. On a 200-tile refresh with
        # duplicate URLs (posters + retries) this saves the redundant
        # ffmpeg fan-out.
        if cache_path.is_file() and cache_path.stat().st_size > 0:
            tmp_path.unlink(missing_ok=True)
            return _OpenedFileResponse(cache_path, media_type="image/jpeg", headers=cache_headers)

        if is_still_image and await asyncio.to_thread(_image_has_transparency, video):
            cmd[cmd.index("-vf") + 1] = _alpha_thumbnail_filter(vf)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()

    if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        detail = (err or b"").decode("utf-8", errors="replace")[:400] or "ffmpeg failed"
        raise HTTPException(status_code=500, detail=f"thumbnail extraction failed: {detail}")

    # Atomic rename inside the same directory — a concurrent request that
    # generated the same key would just clobber with an identical byte
    # sequence, so no locking needed.
    tmp_path.replace(cache_path)
    return _OpenedFileResponse(cache_path, media_type="image/jpeg", headers=cache_headers)


def _parse_preview_dims(dims: str) -> tuple[int, int]:
    """Same ``WxH`` parser as ``_parse_thumb_dims`` but with the
    preview-specific dimension cap. Kept separate so tightening one
    doesn't silently loosen the other.
    """

    if "x" not in dims:
        raise ValueError(f"invalid preview dims {dims!r} (expected WxH)")
    w_s, h_s = dims.split("x", 1)
    try:
        w = int(w_s)
        h = int(h_s)
    except ValueError as exc:
        raise ValueError(f"invalid preview dims {dims!r}: not integers") from exc
    if w <= 0 or h <= 0 or w > _PREVIEW_MAX_DIM or h > _PREVIEW_MAX_DIM:
        raise ValueError(
            f"invalid preview dims {w}x{h}: must be 1..{_PREVIEW_MAX_DIM} on each axis"
        )
    return w, h


async def _preview_response(
    video: Path,
    width: int,
    height: int,
    fps: int,
    *,
    cache_root: Path,
    if_none_match: str | None = None,
    if_modified_since: str | None = None,
) -> Response:
    """Return a small H.264-baseline MP4 of ``video`` scaled to fit
    ``width``x``height`` at ``fps`` frames per second.

    Cached on disk under ``.hololab-previews/`` keyed by
    (transcode version, path, mtime_ns, w, h, fps). Cache misses run ffmpeg with
    ``ultrafast``/``baseline``/``+faststart`` — decoder work stays on
    the node (which typically has a real CPU) while the frontend
    streams the ~100 KiB output.

    Concurrent transcodes are capped process-wide (see
    ``_PREVIEW_TRANSCODE_CONCURRENCY``) so a 21-tile grid opening cold
    doesn't spawn 21 ffmpeg processes at once.
    """

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise HTTPException(status_code=501, detail="ffmpeg not available on this node")

    try:
        stat = video.stat()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"stat failed: {exc}") from exc

    key_material = f"{video.resolve()}|{stat.st_mtime_ns}|{width}x{height}|fps={fps}".encode()
    legacy_digest = hashlib.sha256(key_material).hexdigest()[:32]
    digest = f"{_PREVIEW_VERSION}-{legacy_digest}"

    not_modified = _conditional_304(
        etag=digest,
        mtime_ns=stat.st_mtime_ns,
        if_none_match=if_none_match,
        # Source mtime alone cannot validate a different transcode recipe.
        if_modified_since=None,
    )
    if not_modified is not None:
        return not_modified

    cache_dir = cache_root / _PREVIEW_CACHE_DIRNAME
    cache_path = cache_dir / f"{digest}.mp4"
    legacy_path = cache_dir / f"{legacy_digest}.mp4"

    cache_headers = _cache_headers(
        max_age=_PREVIEW_CLIENT_CACHE_SECONDS,
        etag=digest,
        mtime_ns=stat.st_mtime_ns,
    )

    if cache_path.is_file() and cache_path.stat().st_size > 0:
        legacy_path.unlink(missing_ok=True)
        return _OpenedFileResponse(cache_path, media_type="video/mp4", headers=cache_headers)

    cache_dir.mkdir(parents=True, exist_ok=True)
    # Unique tmp name so two concurrent transcodes on the same key don't
    # trample each other's output mid-encode. Rename below is atomic on
    # the same filesystem.
    tmp_path = cache_path.with_suffix(f".tmp.{os.getpid()}.mp4")

    # Keep natural aspect ratio; the browser owns letterbox backgrounds.
    # Even dimensions are required by the unchanged yuv420p encoder.
    # Framerate is set
    # via the ``fps=`` FILTER (not ``-r``) — ``fps=N`` resamples by
    # dropping or duplicating frames while preserving the source's
    # timeline, which keeps output duration == source duration to
    # the frame. Using ``-r`` instead let ffmpeg pick output
    # timestamps, which on a 30 fps x 10 s source produced 152
    # frames / 10.133 s instead of 150 / 10.000 s — a 133 ms drift
    # that the frontend's shared-bar scrubber then inherits.
    #
    # ``ultrafast`` + ``baseline`` keep decoders happy on every
    # browser we care about (Chromium, Firefox, Safari all HW-decode
    # H.264 baseline); we trade a small filesize increase for ~5x
    # faster encode.
    #
    # ``-an`` strips audio — the frontend plays grid tiles muted and
    # we don't want to spend bytes on soundtrack we throw away.
    # ``+faststart`` moves the moov box to the head of the file so the
    # ``<video preload="metadata">`` fetch on drawer-open returns
    # something playable in the first few KiB, not after the whole
    # download.
    vf = f"{_even_contain_scale(width, height)},fps={fps}"
    cmd = [
        ffmpeg,
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(video),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-profile:v",
        "baseline",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "28",
        "-an",
        "-movflags",
        "+faststart",
        "-y",
        str(tmp_path),
    ]

    sem = _get_preview_semaphore()
    async with sem:
        # Re-check the cache under the semaphore in case a peer request
        # already wrote it while we were waiting for our slot — saves a
        # redundant ffmpeg spawn under contention.
        if cache_path.is_file() and cache_path.stat().st_size > 0:
            tmp_path.unlink(missing_ok=True)
            return _OpenedFileResponse(cache_path, media_type="video/mp4", headers=cache_headers)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()

    if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        detail = (err or b"").decode("utf-8", errors="replace")[:400] or "ffmpeg failed"
        raise HTTPException(status_code=500, detail=f"preview transcode failed: {detail}")

    tmp_path.replace(cache_path)
    # Retire only this source/dimensions/fps legacy entry, and only after
    # its replacement exists. Unvisited variants are retired on demand.
    legacy_path.unlink(missing_ok=True)
    return _OpenedFileResponse(cache_path, media_type="video/mp4", headers=cache_headers)


async def _tar_response(dir_path: Path) -> StreamingResponse:
    """Build (in the background) and stream a tarball of ``dir_path``.

    We assemble the archive off the event loop with ``asyncio.to_thread`` so
    the loop stays responsive to other requests / heartbeats. For small dirs
    (well under 32 MiB) it stays entirely in memory; larger dirs spool to a
    temp file which is streamed back and cleaned up on close.
    """

    def _make_archive() -> tuple[io.IOBase, int]:
        # Use a real spooled temp file rather than BytesIO so we don't hold
        # the whole tar in RAM for larger directory trees. The spool
        # threshold matches the module-level constant.
        import tempfile

        spooled: io.IOBase = tempfile.SpooledTemporaryFile(max_size=_INMEM_TAR_LIMIT_BYTES)  # noqa: SIM115 — we manage close in the streamer
        with tarfile.open(fileobj=spooled, mode="w") as tar:
            tar.add(dir_path, arcname=".", recursive=True)
        size = spooled.tell()
        spooled.seek(0)
        return spooled, size

    stream, size = await asyncio.to_thread(_make_archive)

    async def _iter():
        try:
            while True:
                chunk = await asyncio.to_thread(stream.read, 64 * 1024)
                if not chunk:
                    return
                yield chunk
        finally:
            stream.close()

    headers = {"Content-Length": str(size)}
    return StreamingResponse(
        _iter(),
        media_type="application/x-tar",
        headers=headers,
    )


async def serve_fileserver(app: FastAPI, *, host: str, port: int) -> None:
    """Run the file server inside the current asyncio loop.

    Thin wrapper around :class:`ServeHandle`. Prefer ``ServeHandle`` for
    code that needs to swap file servers live (e.g. workspace_root
    change) — it exposes ``stop()`` which releases the port cleanly
    before you rebind on the same host:port.
    """

    handle = ServeHandle(app, host=host, port=port)
    await handle.serve()


class ServeHandle:
    """Owning wrapper around a uvicorn :class:`~uvicorn.Server` instance.

    The naive ``await server.serve()`` inside a task looks fine until you
    ``task.cancel()`` it and immediately try to bind on the same port —
    uvicorn doesn't get a chance to release the socket during raw
    cancellation, so the next bind fails with ``EADDRINUSE``. Setting
    ``should_exit = True`` and awaiting the task lets uvicorn tear down
    its transports properly.
    """

    def __init__(self, app: FastAPI, *, host: str, port: int) -> None:
        self._config = uvicorn.Config(app, host=host, port=port, log_level="warning")
        # Give the graceful-shutdown path a chance to release the socket
        # before the next rebind. Uvicorn defaults to 5s; we keep that.
        self._config.timeout_graceful_shutdown = 5
        self._server = uvicorn.Server(self._config)

    async def serve(self) -> None:
        await self._server.serve()

    async def stop(self) -> None:
        """Ask uvicorn to shut down and wait for the socket to close."""

        self._server.should_exit = True
        # Give the reactor a beat to drain and release the port. The
        # actual join is done by the caller who owns the task.
