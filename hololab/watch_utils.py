"""Resilient filesystem watching with polling fallback and native recovery.

Linux hosts and containers can exhaust ``fs.inotify.max_user_instances``
(``EMFILE`` / ``os error 24``) or ``fs.inotify.max_user_watches``
(``ENOSPC`` / ``os error 28``) either at startup or mid-run.  ``watchfiles``
surfaces those failures as ``WatchfilesRustInternalError`` (a ``RuntimeError``
subclass, not ``OSError``).  Without recovery, a single watcher error kills
hot-reload permanently for the lifetime of the process.

:func:`resilient_awatch` keeps the native watcher as the default path, falls
back to ``watchfiles`` polling when native watching hits resource limits or
repeated failures, retries with bounded backoff on transient errors, probes
periodically for native recovery without tearing down the active polling
watcher, and runs an optional reconciliation callback after recovery so edits
made during a failure or handoff window are never silently lost.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from hololab.logging import get_logger

log = get_logger("watch")

_RESOURCE_ERRNOS = frozenset({errno.EMFILE, errno.ENOSPC, errno.ENFILE})
_RESOURCE_MARKERS = (
    "too many open files",
    "os error 24",
    "no space left on device",
    "os error 28",
    "inotify",
)


def is_watch_resource_error(exc: BaseException) -> bool:
    """Return True when *exc* indicates OS file-watch resource exhaustion."""
    if isinstance(exc, OSError) and exc.errno in _RESOURCE_ERRNOS:
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _RESOURCE_MARKERS)


def _env_forces_polling() -> bool:
    raw = os.environ.get("WATCHFILES_FORCE_POLLING", "").strip().lower()
    if not raw:
        return False
    return raw not in {"false", "disable", "disabled", "0"}


def _stop_set(stop_event: Any) -> bool:
    return bool(stop_event is not None and stop_event.is_set())


async def _sleep_or_stop(seconds: float, stop_event: Any) -> None:
    if seconds <= 0 or _stop_set(stop_event):
        return
    if stop_event is not None and isinstance(stop_event, asyncio.Event):
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return
    deadline = time.monotonic() + seconds
    while not _stop_set(stop_event):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 0.2))


async def _probe_native_watch(
    awatch_fn: Callable[..., Any],
    roots: Sequence[Path | str],
    base_kwargs: dict[str, Any],
    *,
    stop_event: Any = None,
) -> bool:
    """Check whether native OS watching can attach without disturbing polling.

    Uses a 1 ms ``rust_timeout`` with ``yield_on_timeout=True`` so a working
    native watcher attaches and yields immediately, while an exhausted host
    fails inside ``RustNotify`` initialization without closing the active
    polling watcher.
    """
    probe_kwargs = {
        **base_kwargs,
        "force_polling": False,
        "yield_on_timeout": True,
        "rust_timeout": 1,
    }
    if stop_event is not None and "stop_event" not in probe_kwargs:
        probe_kwargs["stop_event"] = stop_event
    probe_kwargs.pop("poll_delay_ms", None)
    gen = awatch_fn(*roots, **probe_kwargs)
    try:
        await gen.__anext__()
        return not _stop_set(probe_kwargs.get("stop_event"))
    except StopAsyncIteration:
        return False
    except asyncio.CancelledError:
        raise
    except Exception:
        return False
    finally:
        with contextlib.suppress(Exception):
            await gen.aclose()


async def resilient_awatch(
    roots_factory: Callable[[], Sequence[Path | str]],
    *,
    name: str,
    poll_delay_ms: int = 2500,
    recovery_interval_s: float = 60.0,
    max_recovery_interval_s: float = 300.0,
    retry_delay_s: float = 1.0,
    max_retry_delay_s: float = 30.0,
    stop_event: Any = None,
    on_mode_change: Callable[[str, Exception | None], None] | None = None,
    on_recovered: Callable[[], Awaitable[None]] | None = None,
    **awatch_kwargs: Any,
) -> AsyncIterator[set[tuple[Any, str]]]:
    """Yield filesystem change batches while surviving startup and runtime errors.

    In healthy native mode ``awatch_kwargs`` are forwarded unchanged to
    ``watchfiles.awatch`` (imported dynamically so tests can substitute
    ``sys.modules["watchfiles"]``).  When native watching fails due to resource
    limits (or repeated errors), the generator switches to ``force_polling=True``
    and periodically probes for native recovery.
    """

    caller_yield_on_timeout = bool(awatch_kwargs.get("yield_on_timeout", False))
    caller_force_polling = awatch_kwargs.get("force_polling")
    explicit_polling = caller_force_polling is True or (
        caller_force_polling is None and _env_forces_polling()
    )
    mode = "polling" if explicit_polling else "native"
    reported_mode: str | None = None
    consecutive_native_errors = 0
    backoff = retry_delay_s
    reconcile_backoff = retry_delay_s
    next_reconcile_at = 0.0
    probe_interval = recovery_interval_s
    next_probe_at = time.monotonic() + probe_interval
    needs_reconcile = False

    def set_mode(new_mode: str, exc: Exception | None = None) -> None:
        nonlocal reported_mode
        if on_mode_change is not None and (new_mode != reported_mode or exc is not None):
            on_mode_change(new_mode, exc)
        reported_mode = new_mode

    async def run_reconcile(*, force: bool = False) -> None:
        nonlocal needs_reconcile, reconcile_backoff, next_reconcile_at
        if not needs_reconcile:
            return
        if not force and time.monotonic() < next_reconcile_at:
            return
        if on_recovered is None:
            needs_reconcile = False
            reconcile_backoff = retry_delay_s
            next_reconcile_at = 0.0
            return
        try:
            await on_recovered()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Keep ``needs_reconcile`` set so a transient failure (for example,
            # gateway disconnected during recovery) is retried instead of
            # silently dropping edits from the outage window.
            next_reconcile_at = time.monotonic() + reconcile_backoff
            reconcile_backoff = min(reconcile_backoff * 2, max_retry_delay_s)
            log.warning(
                "watcher recovery reconciliation failed; will retry",
                watcher=name,
                error=str(exc),
                retry_in_s=round(reconcile_backoff, 2),
            )
            return
        needs_reconcile = False
        reconcile_backoff = retry_delay_s
        next_reconcile_at = 0.0

    while not _stop_set(stop_event):
        try:
            roots = list(roots_factory())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            needs_reconcile = True
            set_mode("retrying", exc)
            log.warning(
                "watcher root resolution failed; retrying",
                watcher=name,
                error=str(exc),
                retry_in_s=round(backoff, 2),
            )
            await _sleep_or_stop(backoff, stop_event)
            backoff = min(backoff * 2, max_retry_delay_s)
            continue

        if not roots:
            await _sleep_or_stop(retry_delay_s, stop_event)
            continue

        try:
            from watchfiles import awatch
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            needs_reconcile = True
            set_mode("retrying", exc)
            log.warning(
                "watchfiles import failed; retrying",
                watcher=name,
                error=str(exc),
                retry_in_s=round(backoff, 2),
            )
            await _sleep_or_stop(backoff, stop_event)
            backoff = min(backoff * 2, max_retry_delay_s)
            continue

        call_kwargs = dict(awatch_kwargs)
        if stop_event is not None and "stop_event" not in call_kwargs:
            call_kwargs["stop_event"] = stop_event

        if mode == "polling":
            call_kwargs["force_polling"] = True
            call_kwargs["poll_delay_ms"] = poll_delay_ms
            call_kwargs["yield_on_timeout"] = True
            caller_timeout = call_kwargs.get("rust_timeout")
            probe_tick_ms = max(250, min(poll_delay_ms, 5000))
            if recovery_interval_s > 0:
                probe_tick_ms = min(probe_tick_ms, max(50, int(recovery_interval_s * 1000)))
            if caller_timeout is not None:
                call_kwargs["rust_timeout"] = min(int(caller_timeout), probe_tick_ms)
            else:
                call_kwargs["rust_timeout"] = probe_tick_ms

        try:
            set_mode(mode, None)
            if mode == "native" and needs_reconcile:
                # Run reconciliation before entering a blocking native watch so
                # edits from the outage or handoff window are never missed.
                await run_reconcile(force=True)

            switched_to_native = False
            async for changes in awatch(*roots, **call_kwargs):
                backoff = retry_delay_s
                if mode == "native":
                    consecutive_native_errors = 0
                if needs_reconcile:
                    await run_reconcile()
                if changes or caller_yield_on_timeout:
                    yield changes
                if _stop_set(stop_event):
                    return
                if (
                    mode == "polling"
                    and not explicit_polling
                    and recovery_interval_s > 0
                    and time.monotonic() >= next_probe_at
                ):
                    if await _probe_native_watch(
                        awatch, roots, awatch_kwargs, stop_event=stop_event
                    ):
                        log.info(
                            "watcher recovered to native mode",
                            watcher=name,
                            roots=len(roots),
                        )
                        mode = "native"
                        consecutive_native_errors = 0
                        probe_interval = recovery_interval_s
                        needs_reconcile = True
                        next_reconcile_at = 0.0
                        reconcile_backoff = retry_delay_s
                        switched_to_native = True
                        break
                    probe_interval = min(probe_interval * 2, max_recovery_interval_s)
                    next_probe_at = time.monotonic() + probe_interval
                    log.debug(
                        "native watcher still unavailable; staying in polling mode",
                        watcher=name,
                        next_probe_in_s=round(probe_interval, 1),
                    )
            if _stop_set(stop_event):
                return
            if switched_to_native:
                continue
            # A watch generator ending cleanly without stop_event (e.g. backend
            # EOF) is treated as a transient stop and restarted after a short pause.
            needs_reconcile = True
            await _sleep_or_stop(retry_delay_s, stop_event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            needs_reconcile = True
            resource_limit = is_watch_resource_error(exc)
            if mode == "native" and not explicit_polling:
                consecutive_native_errors += 1
                if resource_limit or consecutive_native_errors >= 2:
                    mode = "polling"
                    probe_interval = recovery_interval_s
                    next_probe_at = time.monotonic() + probe_interval
                    set_mode("polling", exc)
                    log.warning(
                        "native watcher unavailable; falling back to polling",
                        watcher=name,
                        error=str(exc),
                        resource_limit=resource_limit,
                        poll_delay_ms=poll_delay_ms,
                        recovery_probe_s=round(probe_interval, 1),
                    )
                    backoff = retry_delay_s
                    continue
                set_mode("retrying", exc)
                log.warning(
                    "watcher errored; retrying native mode",
                    watcher=name,
                    error=str(exc),
                    retry_in_s=round(backoff, 2),
                )
            else:
                set_mode("retrying", exc)
                log.warning(
                    "polling watcher errored; retrying",
                    watcher=name,
                    error=str(exc),
                    retry_in_s=round(backoff, 2),
                )
            await _sleep_or_stop(backoff, stop_event)
            backoff = min(backoff * 2, max_retry_delay_s)
