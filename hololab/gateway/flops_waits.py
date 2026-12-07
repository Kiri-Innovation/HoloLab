"""CoBrowser backend-mode external wait manager (window.flops.waitForTask mode='backend').

Implements the Flops CoBrowser backend wait contract:
  * SSRF-guarded Flops endpoint validation (allowlist + exact path, no redirects).
  * One-time claim exchange (POST {endpoint}/register) with backend-generated
    ``registration_secret`` persisted before network I/O for idempotent retries.
  * Background lease auto-renewal (POST {endpoint}/{wait_id}/heartbeat) that
    survives browser tab close, SPA navigation, and gateway restarts.
  * Truthful terminal reporting (POST {endpoint}/{wait_id}/complete) with exact
    job outcomes (done->succeeded, failed/interrupted->failed, cancelled->cancelled).
  * RFC 9180 HPKE Base Mode (X25519 / HKDF-SHA256 / AES-256-GCM) completion
    notification sealing with fail-closed anti-downgrade verification and
    persisted idempotent completion payloads.
  * Strict secret hygiene: ``claim_code``, ``registration_secret``, and
    ``wait_token`` are never returned to browsers, never logged, and scrubbed
    from SQLite as soon as a wait ends.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hmac
import json
import os
import re
import secrets
import struct
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

import aiosqlite
import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from hololab.gateway.handles import HandleBook
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.registry import JobsStore
from hololab.logging import get_logger
from hololab.persistence.db import Database

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover - verified installed in runtime
    _HAS_CRYPTOGRAPHY = False

log = get_logger("gateway.flops_waits")

HPKE_VERSION = 1
HPKE_ALG = "HPKE-X25519-HKDF-SHA256-AES256GCM"
HPKE_INFO = b"flops:external-wait:completion-notification:v1"
_SUITE_KEM = b"KEM" + struct.pack(">H", 0x0020)
_SUITE_HPKE = b"HPKE" + struct.pack(">HHH", 0x0020, 0x0001, 0x0002)

DEFAULT_ALLOWED_FLOPS_ORIGINS: frozenset[str] = frozenset({"https://flops.xenotech.studio"})
EXTERNAL_WAITS_PATH = "/api/external-waits"

MAX_COMPLETE_BODY_BYTES = 16 * 1024
MAX_SEALED_CIPHERTEXT_BYTES = 12_000
DEFAULT_POLL_INTERVAL_S = 2.0
DEFAULT_HTTP_TIMEOUT_S = 10.0

ACTIVE_WAIT_STATES = frozenset({"claiming", "active", "completing"})
TERMINAL_WAIT_STATES = frozenset({"completed", "revoked", "expired", "timed_out", "failed"})
TERMINAL_JOB_STATES = frozenset(
    {
        JobState.DONE.value,
        JobState.FAILED.value,
        JobState.CANCELLED.value,
        JobState.INTERRUPTED.value,
    }
)

_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_ASCII_PRINTABLE_RE = re.compile(r"^[\x20-\x7E]+$")

_CREATE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS flops_external_waits (
        local_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        workflow_id TEXT,
        workflow_name TEXT,
        snapshot_id TEXT,
        graph_node_id TEXT,
        display_name TEXT,
        algorithm_name TEXT,
        algorithm_version TEXT,
        compute_node_id TEXT,
        site_origin TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        allow_notification INTEGER NOT NULL DEFAULT 0,
        expected_seal_pubkey TEXT,
        claim_code TEXT,
        claim_expires_at REAL,
        registration_secret TEXT,
        wait_id TEXT,
        wait_token TEXT,
        seal_pubkey TEXT,
        seal_downgraded INTEGER NOT NULL DEFAULT 0,
        lease_seconds INTEGER NOT NULL DEFAULT 180,
        lease_expires_at REAL,
        max_deadline REAL,
        min_heartbeat_interval_s INTEGER NOT NULL DEFAULT 10,
        next_heartbeat_ts REAL,
        state TEXT NOT NULL,
        terminal_outcome TEXT,
        terminal_job_state TEXT,
        completion_id TEXT,
        complete_payload_json TEXT,
        last_error TEXT,
        created_ts REAL NOT NULL,
        updated_ts REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_flops_waits_job_state
        ON flops_external_waits(job_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_flops_waits_state_hb
        ON flops_external_waits(state, next_heartbeat_ts)
    """,
)


# ---------------------------------------------------------------------------
# Pure protocol & crypto helpers (RFC 9180 HPKE + SSRF + sanitization)
# ---------------------------------------------------------------------------


def allowed_flops_origins_from_env() -> frozenset[str]:
    """Build the allowed Flops origin set from defaults + optional env var."""
    raw = os.environ.get("HOLOLAB_FLOPS_ALLOWED_ORIGINS", "").strip()
    if not raw:
        return DEFAULT_ALLOWED_FLOPS_ORIGINS
    origins: set[str] = set()
    for part in raw.split(","):
        origin = part.strip().rstrip("/")
        if not origin:
            continue
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            log.warning("ignoring invalid origin in HOLOLAB_FLOPS_ALLOWED_ORIGINS")
            continue
        origins.add(f"{parsed.scheme}://{parsed.netloc}")
    return frozenset(origins) if origins else DEFAULT_ALLOWED_FLOPS_ORIGINS


def validate_endpoint(
    endpoint: str,
    allowed_origins: frozenset[str] = DEFAULT_ALLOWED_FLOPS_ORIGINS,
) -> str:
    """Strictly validate Flops external-waits endpoint against SSRF allowlist."""
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 2048:
        raise ValueError("untrusted Flops endpoint")
    parsed = urlsplit(endpoint)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("untrusted Flops endpoint")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in allowed_origins or parsed.path != EXTERNAL_WAITS_PATH:
        raise ValueError("untrusted Flops endpoint")
    return f"{origin}{EXTERNAL_WAITS_PATH}"


def validate_site_origin(origin: str) -> str:
    """Validate canonical http(s) site origin without path/query/userinfo."""
    if not isinstance(origin, str) or not origin or len(origin) > 512:
        raise ValueError("invalid site_origin")
    parsed = urlsplit(origin)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ValueError("invalid site_origin")
    return f"{parsed.scheme}://{parsed.netloc}"


def _is_loopback_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.lower()
    return host in ("localhost", "127.0.0.1", "::1", "[::1]")


def safe_notification_url(site_origin: str, path: str) -> str | None:
    """Return same-origin URL only when eligible per CoBrowser spec §3.2."""
    parsed_origin = urlsplit(site_origin)
    protocol_ok = parsed_origin.scheme == "https" or (
        parsed_origin.scheme == "http" and _is_loopback_host(parsed_origin.hostname)
    )
    if not protocol_ok:
        return None
    if not path.startswith("/"):
        return None
    href = f"{parsed_origin.scheme}://{parsed_origin.netloc}{path}"
    parsed = urlsplit(href)
    if (
        f"{parsed.scheme}://{parsed.netloc}" != site_origin
        or parsed.username
        or parsed.password
        or len(href) > 2048
        or "\\" in href
        or not _ASCII_PRINTABLE_RE.match(href)
    ):
        return None
    return href


def sanitize_plain_text(text: str, max_len: int) -> str:
    """Strip Unicode Cc/Cf control & bidi chars, collapse spaces, clamp length."""
    replaced = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(ch for ch in replaced if unicodedata.category(ch) not in ("Cc", "Cf"))
    collapsed = " ".join(cleaned.split())
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 1:
        return collapsed[:max_len]
    return collapsed[: max_len - 1] + "…"


def sanitize_identifier(raw: str, max_len: int = 64) -> str:
    limit = max(1, min(64, max_len))
    cleaned = _ID_CLEAN_RE.sub("_", raw).strip("_")
    return cleaned[:limit]


def map_job_state_to_outcome(state: str | None) -> str | None:
    if state == JobState.DONE.value:
        return "succeeded"
    if state == JobState.CANCELLED.value:
        return "cancelled"
    if state in (JobState.FAILED.value, JobState.INTERRUPTED.value):
        return "failed"
    return None


def parse_iso_utc(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def format_iso_utc(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode_32(value: Any) -> bytes | None:
    if not isinstance(value, str) or not value or "=" in value:
        return None
    try:
        padded = value + "=" * ((4 - len(value) % 4) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error):
        return None
    if len(raw) != 32 or not any(raw) or _b64url_encode(raw) != value:
        return None
    return raw


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )


def _hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    return hmac.digest(salt if salt else b"\x00" * 32, ikm, "sha256")


def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    out, prev, counter = bytearray(), b"", 1
    while len(out) < length:
        prev = hmac.digest(prk, prev + info + bytes((counter,)), "sha256")
        out.extend(prev)
        counter += 1
    return bytes(out[:length])


def _labeled_extract(suite_id: bytes, salt: bytes, label: bytes, ikm: bytes) -> bytes:
    return _hkdf_extract(salt, b"HPKE-v1" + suite_id + label + ikm)


def _labeled_expand(suite_id: bytes, prk: bytes, label: bytes, info: bytes, length: int) -> bytes:
    return _hkdf_expand(
        prk,
        struct.pack(">H", length) + b"HPKE-v1" + suite_id + label + info,
        length,
    )


def validate_notification_seal(
    raw_seal: Any,
    *,
    wait_id: str,
    site_origin: str,
    expected_pubkey: str | None,
) -> tuple[str | None, bool]:
    """Validate register's ``notification_seal`` with fail-closed downgrade guard.

    Returns ``(seal_pubkey, downgraded)``. When ``downgraded`` is True, callers
    MUST NOT send plaintext ``notification`` on completion.
    """
    if raw_seal is None:
        return (None, expected_pubkey is not None)
    if not isinstance(raw_seal, dict):
        return (None, True)
    pubkey = raw_seal.get("pubkey")
    if (
        type(raw_seal.get("v")) is not int
        or raw_seal.get("v") != HPKE_VERSION
        or raw_seal.get("alg") != HPKE_ALG
        or raw_seal.get("wait_id") != wait_id
        or raw_seal.get("phase") != "terminal"
        or raw_seal.get("origin") != site_origin
        or _b64url_decode_32(pubkey) is None
    ):
        return (None, True)
    if expected_pubkey is not None and not hmac.compare_digest(str(pubkey), expected_pubkey):
        return (None, True)
    return (str(pubkey), False)


def seal_completion_notification(
    *,
    pubkey_b64url: str,
    wait_id: str,
    origin: str,
    completion_id: str,
    outcome: str,
    result_ref: str,
    notification: dict[str, str],
) -> dict[str, Any]:
    """Seal completion notification using RFC 9180 HPKE Base Mode.

    Matches Flops CoBrowser spec §5.5 / §6.2 byte-for-byte:
      DHKEM(X25519, HKDF-SHA256) + HKDF-SHA256 + AES-256-GCM.
    """
    if not _HAS_CRYPTOGRAPHY:
        raise RuntimeError("cryptography package is not installed")
    pk_r = _b64url_decode_32(pubkey_b64url)
    if pk_r is None:
        raise ValueError("invalid recipient X25519 public key")

    sk_e = X25519PrivateKey.generate()
    enc = sk_e.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    dh = sk_e.exchange(X25519PublicKey.from_public_bytes(pk_r))
    if len(dh) != 32 or not any(dh):
        raise ValueError("low-order X25519 shared secret")

    eae_prk = _labeled_extract(_SUITE_KEM, b"", b"eae_prk", dh)
    shared_secret = _labeled_expand(_SUITE_KEM, eae_prk, b"shared_secret", enc + pk_r, 32)
    psk_id_hash = _labeled_extract(_SUITE_HPKE, b"", b"psk_id_hash", b"")
    info_hash = _labeled_extract(_SUITE_HPKE, b"", b"info_hash", HPKE_INFO)
    ks_context = b"\x00" + psk_id_hash + info_hash
    secret = _labeled_extract(_SUITE_HPKE, shared_secret, b"secret", b"")
    key = _labeled_expand(_SUITE_HPKE, secret, b"key", ks_context, 32)
    nonce = _labeled_expand(_SUITE_HPKE, secret, b"base_nonce", ks_context, 12)

    aad = _canonical_json_bytes(
        {
            "v": HPKE_VERSION,
            "alg": HPKE_ALG,
            "wait_id": wait_id,
            "phase": "terminal",
            "origin": origin,
            "completion_id": completion_id,
            "outcome": outcome,
            "result_ref": result_ref,
        }
    )
    plaintext = _canonical_json_bytes(
        {
            "v": HPKE_VERSION,
            "wait_id": wait_id,
            "phase": "terminal",
            "origin": origin,
            "completion_id": completion_id,
            "outcome": outcome,
            "result_ref": result_ref,
            "notification": notification,
        }
    )
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    if len(ciphertext) > MAX_SEALED_CIPHERTEXT_BYTES:
        raise ValueError("sealed notification exceeds 12000-byte ciphertext limit")
    return {
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "enc": _b64url_encode(enc),
        "ciphertext": _b64url_encode(ciphertext),
    }


def _short_id(raw: str) -> str:
    return raw[:8] if len(raw) > 12 else raw


def build_completion_notification(
    row: dict[str, Any],
    *,
    job: Job | None,
    output_handles: dict[str, str],
    outcome: str,
    terminal_state: str,
    note: str | None = None,
) -> dict[str, str]:
    """Construct Agent-meaningful completion notification within spec bounds."""
    job_id = str(row["job_id"])
    label = (
        row.get("display_name")
        or (job.algorithm_name if job else None)
        or row.get("algorithm_name")
        or row.get("graph_node_id")
        or job_id
    )
    algo_name = (job.algorithm_name if job else None) or row.get("algorithm_name") or ""
    algo_ver = (job.algorithm_version if job else None) or row.get("algorithm_version") or ""
    algo_spec = f"{algo_name}@{algo_ver}" if algo_ver else algo_name
    graph_node_id = (job.graph_node_id if job else None) or row.get("graph_node_id") or ""
    workflow_id = (job.workflow_id if job else None) or row.get("workflow_id")
    workflow_name = row.get("workflow_name") or workflow_id or "workflow"
    snapshot_id = (job.snapshot_id if job else None) or row.get("snapshot_id")
    compute_node_id = (job.node_id if job else None) or row.get("compute_node_id")
    job_ref = f"hololab://job/{job_id}"
    resolve_path = f"/api/resolve?ref={quote(job_ref, safe='')}"

    meta_parts = []
    if snapshot_id:
        meta_parts.append(f"snapshot={snapshot_id}")
    if compute_node_id:
        meta_parts.append(f"compute_node={compute_node_id}")
    meta_suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""

    if outcome == "succeeded" and terminal_state == JobState.DONE.value:
        out_items = [(p, h) for p, h in output_handles.items() if p and h]
        shown = [f"{p}=hololab://handle/{h}" for p, h in out_items[:4]]
        extra = f" (+{len(out_items) - 4} more)" if len(out_items) > 4 else ""
        outputs_text = f" Outputs: {', '.join(shown)}{extra}." if shown else ""
        title = sanitize_plain_text(f"HoloLab node done: {label}", 120)
        count_label = f"{len(out_items)} output(s)" if out_items else f"job {_short_id(job_id)}"
        subtitle = sanitize_plain_text(f"{workflow_name} · {graph_node_id} · {count_label}", 240)
        agent_text = sanitize_plain_text(
            f"HoloLab node {label} ({algo_spec}, graph_node={graph_node_id}) finished with state=done in workflow {workflow_name}. Job: {job_ref}{meta_suffix}.{outputs_text} Inspect: GET {resolve_path}.",
            600,
        )
    elif outcome == "cancelled":
        title = sanitize_plain_text(f"HoloLab node cancelled: {label}", 120)
        subtitle = sanitize_plain_text(f"{workflow_name} · {graph_node_id} · cancelled", 240)
        agent_text = sanitize_plain_text(
            f"HoloLab node {label} ({algo_spec}, graph_node={graph_node_id}) ended with state=cancelled in workflow {workflow_name}. Job: {job_ref}{meta_suffix}. Inspect: GET {resolve_path}.",
            600,
        )
    else:
        reason = (
            (job.fail_reason.value if job and job.fail_reason else None)
            or ("interrupted" if terminal_state == JobState.INTERRUPTED.value else None)
            or note
            or "failed"
        )
        exit_bit = f" (exit {job.fail_exit_code})" if job and job.fail_exit_code is not None else ""
        raw_msg = (job.fail_message if job and job.fail_message else None) or note or ""
        detail = sanitize_plain_text(raw_msg, 140) if raw_msg else ""
        detail_bit = f" — {detail}" if detail else ""
        log_path = f"/api/jobs/{quote(job_id, safe='')}/log?tail=200&stream=stderr"
        title = sanitize_plain_text(
            f"HoloLab node interrupted: {label}"
            if terminal_state == JobState.INTERRUPTED.value
            else f"HoloLab node failed: {label}",
            120,
        )
        subtitle = sanitize_plain_text(
            f"{workflow_name} · {graph_node_id} · {reason}{exit_bit}", 240
        )
        agent_text = sanitize_plain_text(
            f"HoloLab node {label} ({algo_spec}, graph_node={graph_node_id}) ended with state={terminal_state} in workflow {workflow_name}. Reason: {reason}{exit_bit}{detail_bit}. Job: {job_ref}{meta_suffix}. Logs: GET {log_path} | Resolve: GET {resolve_path}.",
            600,
        )

    notif: dict[str, str] = {
        "title": title,
        "subtitle": subtitle,
        "agentText": agent_text,
    }
    if workflow_id:
        url = safe_notification_url(
            str(row["site_origin"]), f"/w/{quote(str(workflow_id), safe='')}"
        )
        if url:
            notif["url"] = url
    return notif


def build_complete_request_body(
    row: dict[str, Any],
    *,
    job: Job | None,
    output_handles: dict[str, str],
    outcome: str,
    terminal_state: str,
    note: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the complete JSON body once (plaintext, HPKE-sealed, or minimal)."""
    job_id = str(row["job_id"])
    completion_id = sanitize_identifier(f"hlc_{sanitize_identifier(job_id, 32)}_{outcome}", 64)
    result_ref = sanitize_identifier(job_id, 64)
    body: dict[str, Any] = {
        "completion_id": completion_id,
        "outcome": outcome,
    }
    if result_ref:
        body["result"] = {"ref": result_ref}

    allow_notification = bool(row.get("allow_notification"))
    seal_pubkey = row.get("seal_pubkey")
    seal_downgraded = bool(row.get("seal_downgraded"))

    if allow_notification and not seal_downgraded:
        notification = build_completion_notification(
            row,
            job=job,
            output_handles=output_handles,
            outcome=outcome,
            terminal_state=terminal_state,
            note=note,
        )
        if seal_pubkey:
            try:
                body["notification_sealed"] = seal_completion_notification(
                    pubkey_b64url=str(seal_pubkey),
                    wait_id=str(row["wait_id"]),
                    origin=str(row["site_origin"]),
                    completion_id=completion_id,
                    outcome=outcome,
                    result_ref=result_ref,
                    notification=notification,
                )
            except Exception as exc:
                # Fail-closed: never fall back to plaintext notification when
                # sealing was required.
                log.warning(
                    "HPKE sealing failed; sending minimal completion receipt",
                    wait_id=row.get("wait_id"),
                    error=type(exc).__name__,
                )
        else:
            body["notification"] = notification

    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_COMPLETE_BODY_BYTES:
        # Shrink to minimal receipt if somehow over 16 KiB.
        body.pop("notification", None)
        body.pop("notification_sealed", None)

    return completion_id, body


# ---------------------------------------------------------------------------
# Public API schemas (strictly zero-secret)
# ---------------------------------------------------------------------------


class RegisterFlopsWaitRequest(BaseModel):
    job_id: str = Field(..., min_length=1, max_length=128)
    endpoint: str = Field(..., min_length=1, max_length=2048)
    claim_code: str = Field(..., min_length=1, max_length=512)
    claim_expires_at: str | None = Field(default=None, max_length=64)
    wait_id: str | None = Field(default=None, max_length=128)
    notification_seal_pubkey: str | None = Field(default=None, max_length=128)
    allow_notification: bool = False
    site_origin: str = Field(..., min_length=1, max_length=512)
    graph_node_id: str | None = Field(default=None, max_length=128)
    display_name: str | None = Field(default=None, max_length=240)
    workflow_id: str | None = Field(default=None, max_length=128)
    workflow_name: str | None = Field(default=None, max_length=240)


def _public_summary(row: dict[str, Any], *, duplicate: bool = False) -> dict[str, Any]:
    """Return non-sensitive status view for browsers. Never includes secrets."""
    if not row.get("allow_notification"):
        seal_mode = "minimal"
    elif row.get("seal_downgraded"):
        seal_mode = "minimal_downgraded"
    elif row.get("seal_pubkey"):
        seal_mode = "sealed"
    else:
        seal_mode = "plaintext"

    return {
        "local_id": row["local_id"],
        "job_id": row["job_id"],
        "wait_id": row.get("wait_id"),
        "state": row["state"],
        "lease_expires_at": format_iso_utc(row.get("lease_expires_at")),
        "max_deadline": format_iso_utc(row.get("max_deadline")),
        "terminal_outcome": row.get("terminal_outcome"),
        "terminal_job_state": row.get("terminal_job_state"),
        "seal_mode": seal_mode,
        "last_error": row.get("last_error"),
        "created_ts": row["created_ts"],
        "updated_ts": row["updated_ts"],
        "duplicate": duplicate,
    }


def _next_heartbeat_delay(
    *,
    now: float,
    lease_seconds: int,
    lease_expires_at: float | None,
    min_interval_s: int,
) -> float:
    base = max(float(min_interval_s), float(lease_seconds) / 3.0)
    if lease_expires_at is not None:
        margin = max(float(min_interval_s), (lease_expires_at - now) - 15.0)
        return max(float(min_interval_s), min(base, margin))
    return base


# ---------------------------------------------------------------------------
# Manager: durable store + background heartbeat/completion worker
# ---------------------------------------------------------------------------


class FlopsWaitManager:
    """Owns SQLite persistence and background lifecycle of backend waits."""

    def __init__(
        self,
        *,
        db: Database,
        jobs_store: JobsStore,
        handles: HandleBook,
        allowed_origins: frozenset[str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        clock: Any = None,
    ) -> None:
        self._db = db
        self._jobs = jobs_store
        self._handles = handles
        self._allowed_origins = (
            allowed_origins if allowed_origins is not None else allowed_flops_origins_from_env()
        )
        self._external_client = http_client is not None
        self._client = http_client
        self._poll_interval_s = max(0.05, float(poll_interval_s))
        self._clock = clock or time.time
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._tick_lock = asyncio.Lock()
        self._complete_backoff: dict[str, float] = {}

    def _now(self) -> float:
        return float(self._clock())

    def _lock_for_job(self, job_id: str) -> asyncio.Lock:
        lock = self._job_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._job_locks[job_id] = lock
        return lock

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(DEFAULT_HTTP_TIMEOUT_S),
            )
        return self._client

    async def startup(self, *, start_loop: bool = True) -> None:
        async def _init(conn: aiosqlite.Connection) -> None:
            for stmt in _CREATE_STATEMENTS:
                await conn.execute(stmt)

        await self._db.write(_init)
        self._stopping = False
        if start_loop:
            self._task = asyncio.create_task(self._loop(), name="hololab-flops-waits")
            # Trigger immediate recovery sweep for any persisted claiming/active/completing rows.
            self._wake.set()

    async def shutdown(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    def notify_job_update(self, job_id: str, state: str) -> None:
        """Non-blocking hint from gateway job transitions."""
        if state in TERMINAL_JOB_STATES:
            self._wake.set()

    async def list_waits(
        self,
        *,
        job_id: str | None = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        if active_only:
            clauses.append("state IN ('claiming', 'active', 'completing')")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM flops_external_waits {where} ORDER BY created_ts DESC LIMIT ?"
        params.append(capped)
        async with self._db.read() as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute(sql, params) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
        return [_public_summary(r) for r in rows]

    async def register_wait(
        self,
        req: RegisterFlopsWaitRequest,
        *,
        header_origin: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Validate, persist, and claim a backend wait with Flops."""
        try:
            endpoint = validate_endpoint(req.endpoint, self._allowed_origins)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            site_origin = validate_site_origin(req.site_origin)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if header_origin:
            try:
                norm_header = validate_site_origin(header_origin)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="invalid Origin header") from exc
            if norm_header != site_origin:
                raise HTTPException(
                    status_code=400, detail="site_origin does not match request Origin"
                )

        claim_code = req.claim_code.strip()
        if not claim_code or any(ch.isspace() for ch in claim_code):
            raise HTTPException(status_code=400, detail="invalid claim_code")

        expected_pubkey: str | None = None
        if req.notification_seal_pubkey:
            if _b64url_decode_32(req.notification_seal_pubkey) is None:
                raise HTTPException(status_code=400, detail="invalid notification_seal_pubkey")
            expected_pubkey = req.notification_seal_pubkey

        job = await self._jobs.get(req.job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")

        async with self._lock_for_job(req.job_id):
            existing = await self._find_active_for_job(req.job_id)
            if existing is not None:
                same_claim = (
                    existing.get("claim_code") is not None
                    and hmac.compare_digest(str(existing["claim_code"]), claim_code)
                ) or (
                    req.wait_id is not None
                    and existing.get("wait_id") is not None
                    and existing["wait_id"] == req.wait_id
                )
                if same_claim:
                    if existing["state"] == "claiming":
                        return await self._claim_row(existing, immediate=True)
                    return 200, _public_summary(existing, duplicate=True)
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "an active Flops wait already exists for this job",
                        "wait": _public_summary(existing),
                    },
                )

            now = self._now()
            local_id = f"hlbw_{secrets.token_hex(12)}"
            registration_secret = secrets.token_urlsafe(32)
            claim_expires_ts = parse_iso_utc(req.claim_expires_at)
            if claim_expires_ts is None:
                # CoBrowser default claim TTL is 10 minutes.
                claim_expires_ts = now + 600.0

            row: dict[str, Any] = {
                "local_id": local_id,
                "job_id": job.job_id,
                "workflow_id": req.workflow_id or job.workflow_id,
                "workflow_name": req.workflow_name or "",
                "snapshot_id": job.snapshot_id,
                "graph_node_id": req.graph_node_id or job.graph_node_id,
                "display_name": req.display_name or job.algorithm_name,
                "algorithm_name": job.algorithm_name,
                "algorithm_version": job.algorithm_version,
                "compute_node_id": job.node_id,
                "site_origin": site_origin,
                "endpoint": endpoint,
                "allow_notification": 1 if req.allow_notification else 0,
                "expected_seal_pubkey": expected_pubkey,
                "claim_code": claim_code,
                "claim_expires_at": claim_expires_ts,
                "registration_secret": registration_secret,
                "wait_id": req.wait_id,
                "wait_token": None,
                "seal_pubkey": None,
                "seal_downgraded": 0,
                "lease_seconds": 180,
                "lease_expires_at": None,
                "max_deadline": None,
                "min_heartbeat_interval_s": 10,
                "next_heartbeat_ts": None,
                "state": "claiming",
                "terminal_outcome": None,
                "terminal_job_state": None,
                "completion_id": None,
                "complete_payload_json": None,
                "last_error": None,
                "created_ts": now,
                "updated_ts": now,
            }

            async def _insert(conn: aiosqlite.Connection) -> None:
                cols = list(row.keys())
                placeholders = ",".join("?" for _ in cols)
                await conn.execute(
                    f"INSERT INTO flops_external_waits ({','.join(cols)}) VALUES ({placeholders})",
                    [row[c] for c in cols],
                )

            await self._db.write(_insert)

            return await self._claim_row(row, immediate=True)

    async def _find_active_for_job(self, job_id: str) -> dict[str, Any] | None:
        async with self._db.read() as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute(
                "SELECT * FROM flops_external_waits "
                "WHERE job_id = ? AND state IN ('claiming', 'active', 'completing') "
                "ORDER BY created_ts DESC LIMIT 1",
                (job_id,),
            ) as cur:
                r = await cur.fetchone()
        return dict(r) if r is not None else None

    async def _get_row(self, local_id: str) -> dict[str, Any] | None:
        async with self._db.read() as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute(
                "SELECT * FROM flops_external_waits WHERE local_id = ?", (local_id,)
            ) as cur:
                r = await cur.fetchone()
        return dict(r) if r is not None else None

    async def _update_row(self, local_id: str, **fields: Any) -> dict[str, Any] | None:
        fields["updated_ts"] = self._now()
        cols = list(fields.keys())
        assigns = ", ".join(f"{c} = ?" for c in cols)
        values = [fields[c] for c in cols] + [local_id]

        async def _upd(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                f"UPDATE flops_external_waits SET {assigns} WHERE local_id = ?",
                values,
            )

        await self._db.write(_upd)
        return await self._get_row(local_id)

    async def _finalize_row(
        self,
        local_id: str,
        *,
        state: str,
        last_error: str | None = None,
        terminal_outcome: str | None = None,
        terminal_job_state: str | None = None,
    ) -> dict[str, Any] | None:
        """Transition row to terminal state and scrub all secrets at rest."""
        self._complete_backoff.pop(local_id, None)
        fields: dict[str, Any] = {
            "state": state,
            "claim_code": None,
            "registration_secret": None,
            "wait_token": None,
            "next_heartbeat_ts": None,
            "last_error": last_error,
        }
        if terminal_outcome is not None:
            fields["terminal_outcome"] = terminal_outcome
        if terminal_job_state is not None:
            fields["terminal_job_state"] = terminal_job_state
        return await self._update_row(local_id, **fields)

    async def _http_json(
        self,
        url: str,
        *,
        method: str = "POST",
        body_bytes: bytes | None = None,
        bearer: str | None = None,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        headers = {"Accept": "application/json"}
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        client = self._ensure_client()
        resp = await client.request(
            method,
            url,
            content=body_bytes,
            headers=headers,
        )
        parsed: dict[str, Any] = {}
        if resp.content:
            try:
                raw_json = resp.json()
                if isinstance(raw_json, dict):
                    parsed = raw_json
            except ValueError:
                parsed = {}
        return resp.status_code, parsed, dict(resp.headers.items())

    async def _claim_row(
        self, row: dict[str, Any], *, immediate: bool
    ) -> tuple[int, dict[str, Any]]:
        """Exchange claim_code for wait_token via POST {endpoint}/register."""
        local_id = str(row["local_id"])
        now = self._now()
        claim_expires_at = row.get("claim_expires_at")
        if claim_expires_at is not None and now > float(claim_expires_at):
            final = await self._finalize_row(local_id, state="expired", last_error="claim_expired")
            if immediate:
                raise HTTPException(
                    status_code=410, detail="Flops claim code expired before registration"
                )
            return 410, _public_summary(final or row)

        claim_code = row.get("claim_code")
        registration_secret = row.get("registration_secret")
        if not claim_code or not registration_secret:
            final = await self._finalize_row(
                local_id, state="failed", last_error="missing_claim_credentials"
            )
            if immediate:
                raise HTTPException(status_code=500, detail="missing claim credentials")
            return 500, _public_summary(final or row)

        reg_body = json.dumps(
            {
                "claim_code": claim_code,
                "registration_secret": registration_secret,
                "client_finish": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")

        attempts = 2 if immediate else 1
        last_status = 0
        last_err_code = "network_error"

        for attempt in range(attempts):
            try:
                status, data, _ = await self._http_json(
                    f"{row['endpoint']}/register",
                    method="POST",
                    body_bytes=reg_body,
                )
                last_status = status
            except (httpx.HTTPError, OSError) as exc:
                last_status = 0
                last_err_code = type(exc).__name__
                log.warning(
                    "Flops /register transport error",
                    local_id=local_id,
                    attempt=attempt + 1,
                    error=last_err_code,
                )
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.5)
                    continue
                updated = await self._update_row(local_id, last_error=last_err_code)
                self._wake.set()
                return 202, _public_summary(updated or row)

            if status == 200:
                wait_id = str(data.get("wait_id") or "").strip()
                wait_token = str(data.get("wait_token") or "").strip()
                if not wait_id or not wait_token:
                    final = await self._finalize_row(
                        local_id,
                        state="failed",
                        last_error="invalid_register_response",
                    )
                    if immediate:
                        raise HTTPException(
                            status_code=502,
                            detail="Flops returned an invalid register response",
                        )
                    return 502, _public_summary(final or row)

                seal_pubkey, downgraded = validate_notification_seal(
                    data.get("notification_seal"),
                    wait_id=wait_id,
                    site_origin=str(row["site_origin"]),
                    expected_pubkey=row.get("expected_seal_pubkey"),
                )
                lease_seconds = max(30, int(data.get("lease_seconds") or 180))
                min_interval = max(10, int(data.get("min_heartbeat_interval_seconds") or 10))
                lease_expires_ts = parse_iso_utc(data.get("lease_expires_at"))
                max_deadline_ts = parse_iso_utc(data.get("max_deadline"))
                now2 = self._now()
                next_hb = now2 + _next_heartbeat_delay(
                    now=now2,
                    lease_seconds=lease_seconds,
                    lease_expires_at=lease_expires_ts,
                    min_interval_s=min_interval,
                )

                updated = await self._update_row(
                    local_id,
                    state="active",
                    wait_id=wait_id,
                    wait_token=wait_token,
                    claim_code=None,
                    seal_pubkey=seal_pubkey,
                    seal_downgraded=1 if downgraded else 0,
                    lease_seconds=lease_seconds,
                    lease_expires_at=lease_expires_ts,
                    max_deadline=max_deadline_ts,
                    min_heartbeat_interval_s=min_interval,
                    next_heartbeat_ts=next_hb,
                    last_error=None,
                )
                log.info(
                    "Flops backend wait registered",
                    local_id=local_id,
                    job_id=row["job_id"],
                    wait_id=wait_id,
                    sealed=bool(seal_pubkey),
                    downgraded=downgraded,
                )
                self._wake.set()
                return 200, _public_summary(updated or row)

            err_code = str(data.get("error") or f"http_{status}")
            last_err_code = err_code
            if status >= 500 and attempt + 1 < attempts:
                await asyncio.sleep(0.5)
                continue

            if status >= 500:
                updated = await self._update_row(local_id, last_error=err_code)
                self._wake.set()
                return 202, _public_summary(updated or row)

            # Permanent 4xx failure (400/404/409/410) — scrub secrets and fail.
            final_state = "expired" if err_code == "claim_expired" else "failed"
            final = await self._finalize_row(local_id, state=final_state, last_error=err_code)
            log.warning(
                "Flops /register rejected",
                local_id=local_id,
                status=status,
                error=err_code,
            )
            if immediate:
                http_code = status if status in (400, 404, 409, 410) else 502
                raise HTTPException(
                    status_code=http_code,
                    detail=f"Flops register failed ({err_code})",
                )
            return status, _public_summary(final or row)

        updated = await self._update_row(local_id, last_error=last_err_code)
        self._wake.set()
        return (202 if last_status in (0, 500, 502, 503, 504) else 502), _public_summary(
            updated or row
        )

    async def _send_heartbeat(self, row: dict[str, Any]) -> None:
        local_id = str(row["local_id"])
        wait_id = str(row.get("wait_id") or "")
        wait_token = str(row.get("wait_token") or "")
        if not wait_id or not wait_token:
            await self._finalize_row(local_id, state="failed", last_error="missing_wait_token")
            return

        min_interval = max(10, int(row.get("min_heartbeat_interval_s") or 10))
        lease_seconds = max(30, int(row.get("lease_seconds") or 180))

        try:
            status, data, headers = await self._http_json(
                f"{row['endpoint']}/{quote(wait_id, safe='')}/heartbeat",
                method="POST",
                body_bytes=b"{}",
                bearer=wait_token,
            )
        except (httpx.HTTPError, OSError) as exc:
            now = self._now()
            await self._update_row(
                local_id,
                next_heartbeat_ts=now + max(10.0, float(min_interval)),
                last_error=type(exc).__name__,
            )
            log.warning(
                "Flops heartbeat transport error",
                local_id=local_id,
                wait_id=wait_id,
                error=type(exc).__name__,
            )
            return

        now = self._now()
        if status == 200:
            lease_expires_ts = parse_iso_utc(data.get("lease_expires_at"))
            max_deadline_ts = parse_iso_utc(data.get("max_deadline"))
            new_lease_s = int(data.get("lease_seconds") or lease_seconds)
            next_hb = now + _next_heartbeat_delay(
                now=now,
                lease_seconds=new_lease_s,
                lease_expires_at=lease_expires_ts,
                min_interval_s=min_interval,
            )
            await self._update_row(
                local_id,
                lease_seconds=new_lease_s,
                lease_expires_at=lease_expires_ts
                if lease_expires_ts is not None
                else row.get("lease_expires_at"),
                max_deadline=max_deadline_ts
                if max_deadline_ts is not None
                else row.get("max_deadline"),
                next_heartbeat_ts=next_hb,
                last_error=None,
            )
            return

        if status == 429:
            retry_after_raw = headers.get("Retry-After") or headers.get("retry-after")
            try:
                retry_s = max(float(min_interval), float(retry_after_raw or min_interval))
            except ValueError:
                retry_s = float(min_interval)
            await self._update_row(
                local_id,
                next_heartbeat_ts=now + retry_s,
                last_error="too_frequent",
            )
            return

        if status == 410:
            remote_state = str(data.get("state") or "expired")
            mapped = (
                remote_state if remote_state in ("revoked", "expired", "timed_out") else "expired"
            )
            await self._finalize_row(
                local_id,
                state=mapped,
                last_error=f"not_active:{remote_state}",
            )
            log.info(
                "Flops wait no longer active during heartbeat",
                local_id=local_id,
                wait_id=wait_id,
                remote_state=remote_state,
            )
            return

        if status in (401, 404):
            await self._finalize_row(
                local_id,
                state="failed",
                last_error=f"heartbeat_http_{status}",
            )
            return

        # 5xx transient error — retry after min interval.
        await self._update_row(
            local_id,
            next_heartbeat_ts=now + max(10.0, float(min_interval)),
            last_error=f"heartbeat_http_{status}",
        )

    async def _prepare_completion(
        self,
        row: dict[str, Any],
        *,
        job: Job | None,
        outcome: str,
        terminal_state: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Build & durably cache the completion payload once before HTTP I/O."""
        local_id = str(row["local_id"])
        output_handles: dict[str, str] = {}
        if job is not None and outcome == "succeeded":
            done_handles = await self._handles.list_by_job(job.job_id)
            output_handles = {
                h.output_port_name: h.handle_id for h in done_handles if h.output_port_name
            }

        completion_id, body = build_complete_request_body(
            row,
            job=job,
            output_handles=output_handles,
            outcome=outcome,
            terminal_state=terminal_state,
            note=note,
        )
        payload_json = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        updated = await self._update_row(
            local_id,
            state="completing",
            terminal_outcome=outcome,
            terminal_job_state=terminal_state,
            completion_id=completion_id,
            complete_payload_json=payload_json,
            next_heartbeat_ts=None,
        )
        return updated or row

    async def _send_complete(self, row: dict[str, Any]) -> None:
        """Send persisted completion payload idempotently (reusing exact HPKE enc/ct)."""
        local_id = str(row["local_id"])
        wait_id = str(row.get("wait_id") or "")
        wait_token = str(row.get("wait_token") or "")
        payload_json = row.get("complete_payload_json")
        if not wait_id or not wait_token or not payload_json:
            await self._finalize_row(local_id, state="failed", last_error="missing_complete_state")
            return

        now = self._now()
        backoff_until = self._complete_backoff.get(local_id, 0.0)
        if now < backoff_until:
            return

        try:
            status, data, _ = await self._http_json(
                f"{row['endpoint']}/{quote(wait_id, safe='')}/complete",
                method="POST",
                body_bytes=str(payload_json).encode("utf-8"),
                bearer=wait_token,
            )
        except (httpx.HTTPError, OSError) as exc:
            err = type(exc).__name__
            self._complete_backoff[local_id] = now + 2.0
            await self._update_row(local_id, last_error=err)
            log.warning(
                "Flops /complete transport error; will retry idempotently",
                local_id=local_id,
                wait_id=wait_id,
                error=err,
            )
            return

        if status == 200:
            await self._finalize_row(
                local_id,
                state="completed",
                last_error=None,
            )
            log.info(
                "Flops backend wait completed",
                local_id=local_id,
                job_id=row["job_id"],
                wait_id=wait_id,
                outcome=row.get("terminal_outcome"),
                idempotent=bool(data.get("idempotent")),
            )
            return

        if status == 409:
            remote_state = str(data.get("state") or "already_terminal")
            mapped = (
                remote_state if remote_state in ("revoked", "expired", "timed_out") else "failed"
            )
            await self._finalize_row(
                local_id,
                state=mapped,
                last_error=f"already_terminal:{remote_state}",
            )
            log.warning(
                "Flops wait already terminal before complete",
                local_id=local_id,
                wait_id=wait_id,
                remote_state=remote_state,
            )
            return

        if status >= 500:
            self._complete_backoff[local_id] = now + 2.0
            await self._update_row(local_id, last_error=f"complete_http_{status}")
            return

        # Permanent 4xx failure — do not loop forever; scrub secrets.
        await self._finalize_row(
            local_id,
            state="failed",
            last_error=f"complete_http_{status}:{data.get('error', '')}",
        )

    async def tick_once(self) -> bool:
        """Process one sweep across all non-terminal waits. Returns True if any remain."""
        async with self._tick_lock:
            return await self._tick_once_unlocked()

    async def _tick_once_unlocked(self) -> bool:
        async with self._db.read() as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute(
                "SELECT * FROM flops_external_waits "
                "WHERE state IN ('claiming', 'active', 'completing') "
                "ORDER BY created_ts ASC"
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]

        if not rows:
            return False

        for row in rows:
            if self._stopping:
                break
            state = row["state"]
            if state == "claiming":
                await self._claim_row(row, immediate=False)
                continue

            if state == "completing":
                await self._send_complete(row)
                continue

            if state == "active":
                job = await self._jobs.get(str(row["job_id"]))
                if job is None:
                    completing_row = await self._prepare_completion(
                        row,
                        job=None,
                        outcome="failed",
                        terminal_state="not_found",
                        note="Job record was not found on HoloLab.",
                    )
                    await self._send_complete(completing_row)
                    continue

                outcome = map_job_state_to_outcome(job.state.value)
                if outcome is not None:
                    completing_row = await self._prepare_completion(
                        row,
                        job=job,
                        outcome=outcome,
                        terminal_state=job.state.value,
                    )
                    await self._send_complete(completing_row)
                    continue

                now = self._now()
                next_hb = row.get("next_heartbeat_ts")
                if next_hb is None or now >= float(next_hb):
                    await self._send_heartbeat(row)

        async with (
            self._db.read() as conn,
            conn.execute(
                "SELECT COUNT(*) FROM flops_external_waits "
                "WHERE state IN ('claiming', 'active', 'completing')"
            ) as cur,
        ):
            count_row = await cur.fetchone()
        return bool(count_row and count_row[0] > 0)

    async def _loop(self) -> None:
        while not self._stopping:
            self._wake.clear()
            has_active = False
            try:
                has_active = await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Flops wait sweep error", error=str(exc))
                has_active = True

            if self._stopping:
                break
            if has_active:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=self._poll_interval_s)
            else:
                await self._wake.wait()


# ---------------------------------------------------------------------------
# FastAPI Router
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api/flops-waits", tags=["flops-waits"])


def _manager(request: Request) -> FlopsWaitManager:
    mgr = getattr(request.app.state, "flops_waits", None)
    if mgr is None:
        raise HTTPException(status_code=503, detail="Flops wait service unavailable")
    return mgr


@router.get("")
async def list_flops_waits(
    request: Request,
    job_id: str | None = None,
    active_only: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    waits = await _manager(request).list_waits(job_id=job_id, active_only=active_only, limit=limit)
    return {"waits": waits}


@router.post("/register")
async def register_flops_wait(
    request: Request,
    body: RegisterFlopsWaitRequest,
) -> dict[str, Any]:
    from fastapi.responses import JSONResponse

    status_code, summary = await _manager(request).register_wait(
        body,
        header_origin=request.headers.get("origin"),
    )
    if status_code == 202:
        return JSONResponse(status_code=202, content={"wait": summary})  # type: ignore[return-value]
    return {"wait": summary}
