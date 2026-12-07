"""Tests for CoBrowser backend-mode external waits (FlopsWaitManager + HPKE + recovery)."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hololab.gateway.flops_waits import (
    _SUITE_HPKE,
    _SUITE_KEM,
    HPKE_ALG,
    HPKE_INFO,
    HPKE_VERSION,
    FlopsWaitManager,
    RegisterFlopsWaitRequest,
    _b64url_encode,
    _canonical_json_bytes,
    _labeled_expand,
    _labeled_extract,
    seal_completion_notification,
    validate_endpoint,
    validate_notification_seal,
)
from hololab.gateway.handles import Handle, HandleBook
from hololab.gateway.jobs import Job, JobState
from hololab.gateway.registry import JobsStore
from hololab.persistence.db import open_database
from hololab.protocol.messages import JobFailReason


def _b64url_decode(val: str) -> bytes:
    pad = "=" * ((4 - len(val) % 4) % 4)
    return base64.urlsafe_b64decode((val + pad).encode("ascii"))


def _hpke_open(
    *,
    sk_r: X25519PrivateKey,
    sealed: dict[str, Any],
    aad_obj: dict[str, Any],
) -> dict[str, Any]:
    """RFC 9180 HPKE Base Mode recipient Open() to cryptographically verify sealing."""
    pk_r = sk_r.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    enc = _b64url_decode(sealed["enc"])
    ciphertext = _b64url_decode(sealed["ciphertext"])
    dh = sk_r.exchange(X25519PublicKey.from_public_bytes(enc))
    eae_prk = _labeled_extract(_SUITE_KEM, b"", b"eae_prk", dh)
    shared_secret = _labeled_expand(_SUITE_KEM, eae_prk, b"shared_secret", enc + pk_r, 32)
    psk_id_hash = _labeled_extract(_SUITE_HPKE, b"", b"psk_id_hash", b"")
    info_hash = _labeled_extract(_SUITE_HPKE, b"", b"info_hash", HPKE_INFO)
    ks_context = b"\x00" + psk_id_hash + info_hash
    secret = _labeled_extract(_SUITE_HPKE, shared_secret, b"secret", b"")
    key = _labeled_expand(_SUITE_HPKE, secret, b"key", ks_context, 32)
    nonce = _labeled_expand(_SUITE_HPKE, secret, b"base_nonce", ks_context, 12)
    aad = _canonical_json_bytes(aad_obj)
    plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    return json.loads(plaintext.decode("utf-8"))


# ---------------------------------------------------------------------------
# Pure SSRF & HPKE unit tests
# ---------------------------------------------------------------------------


def test_validate_endpoint_blocks_ssrf() -> None:
    allowed = frozenset({"https://flops.xenotech.studio"})
    assert (
        validate_endpoint("https://flops.xenotech.studio/api/external-waits", allowed)
        == "https://flops.xenotech.studio/api/external-waits"
    )
    for bad in [
        "https://evil.example/api/external-waits",
        "http://flops.xenotech.studio/api/external-waits",
        "http://127.0.0.1:8828/api/external-waits",
        "http://169.254.169.254/latest/meta-data/",
        "https://flops.xenotech.studio/api/external-waits/extra",
        "https://flops.xenotech.studio/api/external-waits?foo=bar",
        "https://flops.xenotech.studio/api/external-waits#frag",
        "https://user:pass@flops.xenotech.studio/api/external-waits",
    ]:
        with pytest.raises(ValueError):
            validate_endpoint(bad, allowed)


def test_hpke_seal_and_open_roundtrip_and_aad_binding() -> None:
    sk_r = X25519PrivateKey.generate()
    pk_r_b64 = _b64url_encode(
        sk_r.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    notification = {
        "title": "HoloLab node done: stg-train",
        "subtitle": "Demo · stg-1 · 1 output(s)",
        "agentText": "HoloLab node stg-train finished. Outputs: splatv=hololab://handle/h-1.",
        "url": "https://hololab.example/w/wf-1",
    }
    sealed = seal_completion_notification(
        pubkey_b64url=pk_r_b64,
        wait_id="xw_123",
        origin="https://hololab.example",
        completion_id="hlc_job1_succeeded",
        outcome="succeeded",
        result_ref="job1",
        notification=notification,
    )
    assert sealed["v"] == HPKE_VERSION
    assert sealed["alg"] == HPKE_ALG
    assert len(sealed["enc"]) == 43
    assert "=" not in sealed["enc"]
    assert "=" not in sealed["ciphertext"]

    aad_obj = {
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "wait_id": "xw_123",
        "phase": "terminal",
        "origin": "https://hololab.example",
        "completion_id": "hlc_job1_succeeded",
        "outcome": "succeeded",
        "result_ref": "job1",
    }
    opened = _hpke_open(sk_r=sk_r, sealed=sealed, aad_obj=aad_obj)
    assert opened["notification"] == notification
    assert opened["wait_id"] == "xw_123"
    assert opened["outcome"] == "succeeded"

    # Tampering with any AAD field must fail AES-GCM verification.
    tampered_aad = dict(aad_obj, outcome="failed")
    with pytest.raises(InvalidTag):
        _hpke_open(sk_r=sk_r, sealed=sealed, aad_obj=tampered_aad)


def test_validate_notification_seal_fail_closed_anti_downgrade() -> None:
    sk = X25519PrivateKey.generate()
    pk_b64 = _b64url_encode(
        sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    other_pk = _b64url_encode(
        X25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    valid_seal = {
        "v": 1,
        "alg": HPKE_ALG,
        "pubkey": pk_b64,
        "wait_id": "xw_1",
        "phase": "terminal",
        "origin": "https://hololab.example",
    }
    assert validate_notification_seal(
        valid_seal,
        wait_id="xw_1",
        site_origin="https://hololab.example",
        expected_pubkey=pk_b64,
    ) == (pk_b64, False)

    # Browser expected sealing, server dropped seal -> downgraded=True (fail-closed)
    assert validate_notification_seal(
        None,
        wait_id="xw_1",
        site_origin="https://hololab.example",
        expected_pubkey=pk_b64,
    ) == (None, True)

    # Pubkey mismatch -> downgraded=True
    assert validate_notification_seal(
        valid_seal,
        wait_id="xw_1",
        site_origin="https://hololab.example",
        expected_pubkey=other_pk,
    ) == (None, True)

    # Origin mismatch -> downgraded=True
    assert validate_notification_seal(
        valid_seal,
        wait_id="xw_1",
        site_origin="https://other.example",
        expected_pubkey=pk_b64,
    ) == (None, True)

    # Plaintext session (neither browser nor register asked for seal) -> not downgraded
    assert validate_notification_seal(
        None,
        wait_id="xw_1",
        site_origin="https://hololab.example",
        expected_pubkey=None,
    ) == (None, False)


# ---------------------------------------------------------------------------
# Stateful mock Flops external-waits cloud server
# ---------------------------------------------------------------------------


class FakeFlopsServer:
    def __init__(
        self,
        *,
        seal_sk: X25519PrivateKey | None = None,
        drop_seal_in_register: bool = False,
    ) -> None:
        self.seal_sk = seal_sk
        self.seal_pk_b64 = (
            _b64url_encode(
                seal_sk.public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw
                )
            )
            if seal_sk is not None
            else None
        )
        self.drop_seal_in_register = drop_seal_in_register
        self.register_calls: list[dict[str, Any]] = []
        self.heartbeat_calls: list[dict[str, Any]] = []
        self.complete_calls: list[dict[str, Any]] = []
        self.claims: dict[str, dict[str, Any]] = {}
        self.waits: dict[str, dict[str, Any]] = {}
        self.fail_next_register_503 = 0
        self.fail_next_complete_503 = 0
        self.next_heartbeat_429 = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if path == "/api/external-waits/register":
            self.register_calls.append(body)
            if self.fail_next_register_503 > 0:
                self.fail_next_register_503 -= 1
                return httpx.Response(503, json={"error": "unavailable"})

            claim_code = body["claim_code"]
            secret = body["registration_secret"]
            existing = self.claims.get(claim_code)
            if existing is not None:
                if existing["secret"] != secret:
                    return httpx.Response(410, json={"error": "claim_used"})
                w = self.waits[existing["wait_id"]]
                return httpx.Response(
                    200,
                    json={
                        "wait_id": w["wait_id"],
                        "state": w["state"],
                        "wait_token": w["token"],
                        "lease_seconds": 60,
                        "lease_expires_at": "2026-12-07T10:10:00Z",
                        "max_deadline": "2026-12-08T10:00:00Z",
                        "min_heartbeat_interval_seconds": 10,
                        "idempotent": True,
                        **({"notification_seal": w["seal"]} if w.get("seal") else {}),
                    },
                )

            wait_id = f"xw_{len(self.waits) + 1}"
            token = f"fxw_secret_{len(self.waits) + 1}"
            seal = None
            if self.seal_pk_b64 and not self.drop_seal_in_register:
                seal = {
                    "v": 1,
                    "alg": HPKE_ALG,
                    "pubkey": self.seal_pk_b64,
                    "wait_id": wait_id,
                    "phase": "terminal",
                    "origin": "https://hololab.example",
                }
            self.claims[claim_code] = {"secret": secret, "wait_id": wait_id}
            self.waits[wait_id] = {
                "wait_id": wait_id,
                "token": token,
                "state": "active",
                "seal": seal,
                "completed_raw": None,
            }
            resp: dict[str, Any] = {
                "wait_id": wait_id,
                "state": "active",
                "wait_token": token,
                "lease_seconds": 60,
                "lease_expires_at": "2026-12-07T10:10:00Z",
                "max_deadline": "2026-12-08T10:00:00Z",
                "min_heartbeat_interval_seconds": 10,
                "idempotent": False,
            }
            if seal is not None:
                resp["notification_seal"] = seal
            return httpx.Response(200, json=resp)

        if path.startswith("/api/external-waits/") and path.endswith("/heartbeat"):
            wait_id = path.split("/")[3]
            auth = request.headers.get("authorization", "")
            self.heartbeat_calls.append({"wait_id": wait_id, "auth": auth, "body": body})
            w = self.waits.get(wait_id)
            if not w or auth != f"Bearer {w['token']}":
                return httpx.Response(404, json={"error": "not_found"})
            if w["state"] != "active":
                return httpx.Response(410, json={"error": "not_active", "state": w["state"]})
            if self.next_heartbeat_429 > 0:
                self.next_heartbeat_429 -= 1
                return httpx.Response(
                    429, headers={"Retry-After": "12"}, json={"error": "too_frequent"}
                )
            return httpx.Response(
                200,
                json={
                    "wait_id": wait_id,
                    "state": "active",
                    "lease_seconds": 60,
                    "lease_expires_at": "2026-12-07T10:12:00Z",
                    "max_deadline": "2026-12-08T10:00:00Z",
                },
            )

        if path.startswith("/api/external-waits/") and path.endswith("/complete"):
            wait_id = path.split("/")[3]
            auth = request.headers.get("authorization", "")
            raw_text = request.content.decode("utf-8")
            self.complete_calls.append(
                {"wait_id": wait_id, "auth": auth, "body": body, "raw": raw_text}
            )
            w = self.waits.get(wait_id)
            if not w or auth != f"Bearer {w['token']}":
                return httpx.Response(404, json={"error": "not_found"})
            if self.fail_next_complete_503 > 0:
                self.fail_next_complete_503 -= 1
                return httpx.Response(503, json={"error": "unavailable"})
            if w["state"] in ("revoked", "expired", "timed_out"):
                return httpx.Response(409, json={"error": "already_terminal", "state": w["state"]})
            if w["completed_raw"] is not None:
                if w["completed_raw"] == raw_text:
                    return httpx.Response(
                        200,
                        json={
                            "wait_id": wait_id,
                            "state": body["outcome"],
                            "idempotent": True,
                            "result_body": "not_retained",
                        },
                    )
                return httpx.Response(409, json={"error": "already_terminal", "state": w["state"]})
            w["state"] = body["outcome"]
            w["completed_raw"] = raw_text
            return httpx.Response(
                200,
                json={
                    "wait_id": wait_id,
                    "state": body["outcome"],
                    "idempotent": False,
                    "result_body": "not_retained",
                },
            )

        return httpx.Response(404, json={"error": "not_found"})


async def _seed_job(
    jobs: JobsStore,
    job_id: str,
    *,
    state: JobState = JobState.RUNNING,
    fail_reason: JobFailReason | None = None,
    fail_exit_code: int | None = None,
    fail_message: str | None = None,
) -> Job:
    now = time.time()
    job = Job(
        job_id=job_id,
        workflow_id="wf-1",
        snapshot_id=None,
        graph_node_id="stg-1",
        node_id="kiri4090",
        algorithm_name="kiri/stg-train",
        algorithm_version="0.4.0",
        state=state,
        fail_reason=fail_reason,
        fail_exit_code=fail_exit_code,
        fail_message=fail_message,
        created_ts=now,
        updated_ts=now,
    )
    await jobs.create(job)
    return job


# ---------------------------------------------------------------------------
# End-to-end backend lifecycle, HPKE sealing, recovery & secret hygiene tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backend_wait_full_lifecycle_hpke_sealed_and_restart_recovery(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "gw.sqlite"
    db = await open_database(db_path)
    jobs = JobsStore(db)
    handles = HandleBook(db)

    await _seed_job(jobs, "job-sealed-1", state=JobState.RUNNING)
    await handles.register(
        Handle(
            handle_id="handle-splatv-1",
            node_id="kiri4090",
            storage="file",
            tags=["splatv"],
            path="/ws/out.splatv",
            job_id="job-sealed-1",
            output_port_name="splatv",
        )
    )

    seal_sk = X25519PrivateKey.generate()
    flops = FakeFlopsServer(seal_sk=seal_sk)
    now_box = [1_700_000_000.0]

    client = httpx.AsyncClient(transport=httpx.MockTransport(flops.handler), follow_redirects=False)
    mgr = FlopsWaitManager(
        db=db,
        jobs_store=jobs,
        handles=handles,
        http_client=client,
        poll_interval_s=0.05,
        clock=lambda: now_box[0],
    )
    await mgr.startup(start_loop=False)

    try:
        req = RegisterFlopsWaitRequest(
            job_id="job-sealed-1",
            endpoint="https://flops.xenotech.studio/api/external-waits",
            claim_code="fxc_claim_1",
            notification_seal_pubkey=flops.seal_pk_b64,
            allow_notification=True,
            site_origin="https://hololab.example",
            graph_node_id="stg-1",
            display_name="stg-train",
            workflow_id="wf-1",
            workflow_name="Demo Pipeline",
        )
        code, summary = await mgr.register_wait(req, header_origin="https://hololab.example")
        assert code == 200
        assert summary["state"] == "active"
        assert summary["wait_id"] == "xw_1"
        assert summary["seal_mode"] == "sealed"
        # Secrets must never leak in public summaries.
        assert "wait_token" not in summary
        assert "registration_secret" not in summary
        assert "claim_code" not in summary

        # Duplicate authorization with a new claim_code must be rejected with 409.
        dup_req = req.model_copy(update={"claim_code": "fxc_claim_duplicate"})
        with pytest.raises(Exception) as exc_info:
            await mgr.register_wait(dup_req, header_origin="https://hololab.example")
        assert getattr(exc_info.value, "status_code", None) == 409
        assert len(flops.register_calls) == 1

        # Advance virtual clock past heartbeat schedule -> backend auto-renews!
        now_box[0] += 35.0
        await mgr.tick_once()
        assert len(flops.heartbeat_calls) == 1
        assert flops.heartbeat_calls[0]["auth"] == "Bearer fxw_secret_1"

        # Simulate Flops 503 on first /complete, then crash & restart gateway!
        flops.fail_next_complete_503 = 1
        job = await jobs.get("job-sealed-1")
        assert job is not None
        job_done = Job(**{**job.__dict__, "state": JobState.DONE})
        await jobs.update(job_done, "job_done", "{}")

        await mgr.tick_once()
        assert len(flops.complete_calls) == 1  # failed with 503

        # Shut down manager #1 and spawn manager #2 on same SQLite DB (restart recovery).
        await mgr.shutdown()
        mgr2 = FlopsWaitManager(
            db=db,
            jobs_store=jobs,
            handles=handles,
            http_client=client,
            poll_interval_s=0.05,
            clock=lambda: now_box[0],
        )
        await mgr2.startup(start_loop=False)
        try:
            now_box[0] += 5.0
            await mgr2.tick_once()
            assert len(flops.complete_calls) == 2
            # Idempotency: exact same HPKE ciphertext & enc bytes reused across restart!
            assert flops.complete_calls[0]["raw"] == flops.complete_calls[1]["raw"]

            complete_body = flops.complete_calls[1]["body"]
            assert complete_body["outcome"] == "succeeded"
            assert "notification" not in complete_body
            assert "notification_sealed" in complete_body

            # Cryptographically decrypt the sealed payload with recipient X25519 private key!
            aad_obj = {
                "v": HPKE_VERSION,
                "alg": HPKE_ALG,
                "wait_id": "xw_1",
                "phase": "terminal",
                "origin": "https://hololab.example",
                "completion_id": complete_body["completion_id"],
                "outcome": "succeeded",
                "result_ref": "job-sealed-1",
            }
            opened = _hpke_open(
                sk_r=seal_sk,
                sealed=complete_body["notification_sealed"],
                aad_obj=aad_obj,
            )
            assert "splatv=hololab://handle/handle-splatv-1" in opened["notification"]["agentText"]
            assert "hololab://job/job-sealed-1" in opened["notification"]["agentText"]
            assert opened["notification"]["url"] == "https://hololab.example/w/wf-1"

            # Verify secrets were scrubbed from SQLite once terminalized.
            async with db.read() as conn:
                conn.row_factory = aiosqlite.Row
                async with conn.execute(
                    "SELECT state, claim_code, registration_secret, wait_token "
                    "FROM flops_external_waits WHERE job_id = 'job-sealed-1'"
                ) as cur:
                    row = dict(await cur.fetchone())  # type: ignore[arg-type]
            assert row["state"] == "completed"
            assert row["claim_code"] is None
            assert row["registration_secret"] is None
            assert row["wait_token"] is None
        finally:
            await mgr2.shutdown()
    finally:
        await client.aclose()
        await db.close()


@pytest.mark.asyncio
async def test_backend_wait_failed_cancelled_interrupted_and_revoked_semantics(
    tmp_path: Path,
) -> None:
    db = await open_database(tmp_path / "gw2.sqlite")
    jobs = JobsStore(db)
    handles = HandleBook(db)
    flops = FakeFlopsServer()
    now_box = [1_700_000_000.0]
    client = httpx.AsyncClient(transport=httpx.MockTransport(flops.handler), follow_redirects=False)
    mgr = FlopsWaitManager(
        db=db,
        jobs_store=jobs,
        handles=handles,
        http_client=client,
        poll_interval_s=0.05,
        clock=lambda: now_box[0],
    )
    await mgr.startup(start_loop=False)

    try:
        # 1. Failed job -> outcome="failed" with fail details and stderr log path
        await _seed_job(
            jobs,
            "job-fail",
            state=JobState.FAILED,
            fail_reason=JobFailReason.OOM,
            fail_exit_code=137,
            fail_message="CUDA out of memory",
        )
        await mgr.register_wait(
            RegisterFlopsWaitRequest(
                job_id="job-fail",
                endpoint="https://flops.xenotech.studio/api/external-waits",
                claim_code="fxc_fail",
                allow_notification=True,
                site_origin="https://hololab.example",
                display_name="stg-train",
            )
        )
        await mgr.tick_once()
        c_fail = flops.complete_calls[-1]["body"]
        assert c_fail["outcome"] == "failed"
        assert "CUDA out of memory" in c_fail["notification"]["agentText"]
        assert (
            "/api/jobs/job-fail/log?tail=200&stream=stderr" in c_fail["notification"]["agentText"]
        )

        # 2. Cancelled job -> outcome="cancelled" (never "succeeded")
        await _seed_job(jobs, "job-cancel", state=JobState.CANCELLED)
        await mgr.register_wait(
            RegisterFlopsWaitRequest(
                job_id="job-cancel",
                endpoint="https://flops.xenotech.studio/api/external-waits",
                claim_code="fxc_cancel",
                allow_notification=True,
                site_origin="https://hololab.example",
                display_name="stg-train",
            )
        )
        await mgr.tick_once()
        c_cancel = flops.complete_calls[-1]["body"]
        assert c_cancel["outcome"] == "cancelled"
        assert "state=cancelled" in c_cancel["notification"]["agentText"]

        # 3. Interrupted job -> outcome="failed" (never "succeeded")
        await _seed_job(jobs, "job-int", state=JobState.INTERRUPTED)
        await mgr.register_wait(
            RegisterFlopsWaitRequest(
                job_id="job-int",
                endpoint="https://flops.xenotech.studio/api/external-waits",
                claim_code="fxc_int",
                allow_notification=True,
                site_origin="https://hololab.example",
                display_name="stg-train",
            )
        )
        await mgr.tick_once()
        c_int = flops.complete_calls[-1]["body"]
        assert c_int["outcome"] == "failed"
        assert "state=interrupted" in c_int["notification"]["agentText"]

        # 4. User revokes wait in Flops -> heartbeat receives 410 revoked -> stops cleanly, no /complete
        await _seed_job(jobs, "job-rev", state=JobState.RUNNING)
        _, s_rev = await mgr.register_wait(
            RegisterFlopsWaitRequest(
                job_id="job-rev",
                endpoint="https://flops.xenotech.studio/api/external-waits",
                claim_code="fxc_rev",
                allow_notification=True,
                site_origin="https://hololab.example",
                display_name="stg-train",
            )
        )
        flops.waits[s_rev["wait_id"]]["state"] = "revoked"
        complete_count_before = len(flops.complete_calls)
        now_box[0] += 35.0
        await mgr.tick_once()
        waits = await mgr.list_waits(job_id="job-rev")
        assert waits[0]["state"] == "revoked"
        assert len(flops.complete_calls) == complete_count_before
    finally:
        await mgr.shutdown()
        await client.aclose()
        await db.close()


@pytest.mark.asyncio
async def test_backend_wait_fail_closed_on_seal_downgrade(tmp_path: Path) -> None:
    db = await open_database(tmp_path / "gw3.sqlite")
    jobs = JobsStore(db)
    handles = HandleBook(db)
    await _seed_job(jobs, "job-dg", state=JobState.DONE)

    seal_sk = X25519PrivateKey.generate()
    flops = FakeFlopsServer(seal_sk=seal_sk, drop_seal_in_register=True)
    client = httpx.AsyncClient(transport=httpx.MockTransport(flops.handler), follow_redirects=False)
    mgr = FlopsWaitManager(
        db=db,
        jobs_store=jobs,
        handles=handles,
        http_client=client,
        poll_interval_s=0.05,
    )
    await mgr.startup(start_loop=False)
    try:
        _, summary = await mgr.register_wait(
            RegisterFlopsWaitRequest(
                job_id="job-dg",
                endpoint="https://flops.xenotech.studio/api/external-waits",
                claim_code="fxc_dg",
                notification_seal_pubkey=flops.seal_pk_b64,
                allow_notification=True,
                site_origin="https://hololab.example",
                display_name="stg-train",
            )
        )
        assert summary["seal_mode"] == "minimal_downgraded"
        await mgr.tick_once()
        body = flops.complete_calls[0]["body"]
        assert body["outcome"] == "succeeded"
        # Anti-downgrade: must NOT send plaintext notification or sealed notification!
        assert "notification" not in body
        assert "notification_sealed" not in body
    finally:
        await mgr.shutdown()
        await client.aclose()
        await db.close()


@pytest.mark.asyncio
async def test_backend_wait_claiming_survives_register_503_and_restart(
    tmp_path: Path,
) -> None:
    db = await open_database(tmp_path / "gw4.sqlite")
    jobs = JobsStore(db)
    handles = HandleBook(db)
    await _seed_job(jobs, "job-claim-retry", state=JobState.RUNNING)

    flops = FakeFlopsServer()
    flops.fail_next_register_503 = 2  # both immediate attempts return 503
    client = httpx.AsyncClient(transport=httpx.MockTransport(flops.handler), follow_redirects=False)
    mgr = FlopsWaitManager(
        db=db,
        jobs_store=jobs,
        handles=handles,
        http_client=client,
        poll_interval_s=0.05,
    )
    await mgr.startup(start_loop=False)
    try:
        code, summary = await mgr.register_wait(
            RegisterFlopsWaitRequest(
                job_id="job-claim-retry",
                endpoint="https://flops.xenotech.studio/api/external-waits",
                claim_code="fxc_retry",
                allow_notification=False,
                site_origin="https://hololab.example",
                display_name="stg-train",
            )
        )
        # Never claims active before Flops returns 200.
        assert code == 202
        assert summary["state"] == "claiming"
        await mgr.shutdown()

        # Restart gateway -> recovers claiming row with same registration_secret!
        mgr2 = FlopsWaitManager(
            db=db,
            jobs_store=jobs,
            handles=handles,
            http_client=client,
            poll_interval_s=0.05,
        )
        await mgr2.startup(start_loop=False)
        try:
            await mgr2.tick_once()
            waits = await mgr2.list_waits(job_id="job-claim-retry")
            assert waits[0]["state"] == "active"
            assert waits[0]["wait_id"] == "xw_1"
            # All 3 /register attempts used the exact same persisted registration_secret.
            secrets_used = {c["registration_secret"] for c in flops.register_calls}
            assert len(secrets_used) == 1
        finally:
            await mgr2.shutdown()
    finally:
        await client.aclose()
        await db.close()
