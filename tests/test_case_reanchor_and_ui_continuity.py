"""End-to-end tests for operator-only multi-source Case reanchor, UI pinned-head continuity, and rollback."""

from __future__ import annotations

import sqlite3
import time
from uuid import uuid4

from fastapi.testclient import TestClient

from hololab.gateway import artifacts as art
from hololab.gateway import case_reanchor as cr
from hololab.gateway.app import create_app
from hololab.protocol import HandleCheckResp, HandleCheckResult
from hololab.protocol.envelope import decode as decode_envelope
from tests.test_case_pinned_upstream_identity import (
    CAM_SHA,
    EXPORT_SHA,
    PI4_NEW_SHA,
    PI4_OLD_SHA,
    RENDER_SHA,
    SRC_SHA,
    _graph,
    _install_fake_runtime,
    _register_fake_node,
    _run_node,
    _setup_two_case_base,
)

OP_TOKEN = "test-reanchor-op-token"
OP_HEADERS = {"Authorization": f"Bearer {OP_TOKEN}"}


def _install_live_handle_shim(monkeypatch, dead_handles: set[str]):
    async def fake_check_handles_live(app, session, handles, *, timeout_s=3.0, item_options=None):
        return {
            h.handle_id: {
                "handle_id": h.handle_id,
                "state": "dead" if h.handle_id in dead_handles else "alive",
                "content_status": "invalid" if h.handle_id in dead_handles else "verified",
                "content_reason": "dead in shim"
                if h.handle_id in dead_handles
                else "verified in shim",
            }
            for h in handles
        }

    monkeypatch.setattr(art, "check_handles_live", fake_check_handles_live)


def _create_broken_v2_split_truth(
    client: TestClient, wid: str, wf_ts: float, live_shas: dict, setup: dict
):
    """Simulate a broken unpinned v2 after pi4_track drifts, producing split truth on Case A."""
    live_shas["k4d/pi4-segment-track"] = PI4_NEW_SHA
    updated_wf = client.post(
        "/api/workflows",
        json={
            "workflow_id": wid,
            "name": "main-canvas",
            "base_updated_ts": wf_ts,
            "graph": _graph(include_render_zv=True, extra_unpinned_pi4=True).model_dump(
                mode="json"
            ),
        },
    ).json()
    draft_ts = updated_wf["updated_ts"]

    # Run cam_8875 on Case A WITHOUT pinning -> creates unpinned v2, syncs Case B & Case Empty to v2,
    # dropping pi4_track + export_zv on Case A & Case B (while Case A gets a brand-new cam_8875 job on v2).
    res_v2 = _run_node(
        client,
        wid,
        setup["case_a"]["case_id"],
        "cam_8875",
        case_revision=setup["case_a"]["revision"],
        expected_draft_updated_ts=draft_ts,
    )
    assert res_v2["attempts"][0]["state"] == "done", res_v2
    v2_vid = res_v2["attempts"][0]["version_id"]
    assert v2_vid != setup["base_vid"]

    # Wait briefly for sibling sync to publish v2 snapshots.
    cases_state = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
    snap_v2 = {}
    for cid in (
        setup["case_a"]["case_id"],
        setup["case_b"]["case_id"],
        setup["case_empty"]["case_id"],
    ):
        att = next(
            a
            for a in cases_state["attempts"]
            if a["case_id"] == cid and a["version_id"] == v2_vid and a["snapshot_id"]
        )
        snap_v2[cid] = att["snapshot_id"]
    return v2_vid, draft_ts, snap_v2


def _build_all_case_sources(
    client: TestClient, wid: str, v1_vid: str, v2_vid: str, setup: dict, snap_v2: dict
):
    cases_state = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
    by_cid_att_v2 = {
        a["case_id"]: a["snapshot_id"]
        for a in cases_state["attempts"]
        if a["version_id"] == v2_vid and a["snapshot_id"]
    }
    out = []
    for c in cases_state["cases"]:
        cid = c["case_id"]
        if cid == setup["case_a"]["case_id"]:
            srcs = [
                {"snapshot_id": setup["case_a"]["snapshot_id"], "version_id": v1_vid},
                {"snapshot_id": snap_v2[cid], "version_id": v2_vid},
            ]
        elif cid == setup["case_b"]["case_id"]:
            srcs = [{"snapshot_id": setup["case_b"]["snapshot_id"], "version_id": v1_vid}]
        else:
            srcs = [{"snapshot_id": by_cid_att_v2[cid], "version_id": v2_vid}]
        out.append({"case_id": cid, "expected_case_revision": c["revision"], "sources": srcs})
    return out


def test_reanchor_ui_continuity_drop_guard_and_atomic_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RUN_MAINTENANCE_TOKEN", OP_TOKEN)
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)
    _install_live_handle_shim(monkeypatch, set())

    app = create_app(db_path=tmp_path / "hololab.sqlite")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "main-canvas",
                "graph": _graph(extra_unpinned_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        v1_vid = setup["base_vid"]
        v2_vid, draft_ts, snap_v2 = _create_broken_v2_split_truth(
            client, wid, wf["updated_ts"], live_shas, setup
        )

        all_sources = _build_all_case_sources(client, wid, v1_vid, v2_vid, setup, snap_v2)

        # Case A has conflicting cam_8875 jobs between v1 (old cam_8875) and v2 (new cam_8875)!
        # Without node_source_overrides -> MUST fail closed with 409.
        base_payload = {
            "request_id": str(uuid4()),
            "expected_head_version_id": v2_vid,
            "expected_draft_updated_ts": draft_ts,
            "target_graph_version_id": v2_vid,
            "pin_source_version_id": v1_vid,
            "case_sources": all_sources,
            "verify_handles_on_node": True,
            "dry_run": True,
        }

        # Missing operator token -> 403
        assert (
            client.post(
                f"/api/workflows/{wid}/cases/versions/reanchor", json=base_payload
            ).status_code
            == 403
        )

        # Missing an active Case -> 422
        assert (
            client.post(
                f"/api/workflows/{wid}/cases/versions/reanchor",
                json={**base_payload, "case_sources": all_sources[:-1]},
                headers=OP_HEADERS,
            ).status_code
            == 422
        )

        # Conflicting cam_8875 job_id without explicit override -> 409
        r_conflict = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor", json=base_payload, headers=OP_HEADERS
        )
        assert r_conflict.status_code == 409, r_conflict.text

        # Supply explicit override picking v2's new cam_8875 for Case A -> dry_run succeeds
        for item in base_payload["case_sources"]:
            if item["case_id"] == setup["case_a"]["case_id"]:
                item["node_source_overrides"] = {"cam_8875": snap_v2[setup["case_a"]["case_id"]]}
        r_dry = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor", json=base_payload, headers=OP_HEADERS
        )
        assert r_dry.status_code == 200, r_dry.text
        dry_data = r_dry.json()
        assert dry_data["dry_run"] is True
        by_cid = {c["case_id"]: c for c in dry_data["cases"]}
        assert by_cid[setup["case_a"]["case_id"]]["inherited_node_count"] == 4
        assert by_cid[setup["case_b"]["case_id"]]["inherited_node_count"] == 4
        assert by_cid[setup["case_empty"]["case_id"]]["inherited_node_count"] == 0

        # Commit v3
        commit_payload = {**base_payload, "dry_run": False}
        r_commit = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor", json=commit_payload, headers=OP_HEADERS
        )
        assert r_commit.status_code == 200, r_commit.text
        v3_data = r_commit.json()
        v3_vid = v3_data["new_version_id"]
        assert v3_vid == dry_data["new_version_id"]

        # Idempotent retry returns exact cached receipt; altered payload with same request_id -> 409
        assert (
            client.post(
                f"/api/workflows/{wid}/cases/versions/reanchor",
                json=commit_payload,
                headers=OP_HEADERS,
            ).json()
            == v3_data
        )
        assert (
            client.post(
                f"/api/workflows/{wid}/cases/versions/reanchor",
                json={**commit_payload, "verify_handles_on_node": False},
                headers=OP_HEADERS,
            ).status_code
            == 409
        )

        # Verify GET /api/snapshots/{s3_a} exposes reanchor_sources and scoped pinned_upstream_identities
        s3_a = next(
            c["snapshot_id"] for c in v3_data["cases"] if c["case_id"] == setup["case_a"]["case_id"]
        )
        snap_a_v3 = client.get(f"/api/snapshots/{s3_a}").json()
        assert len(snap_a_v3["case_evidence"]["reanchor_sources"]) == 2
        assert "pi4_track" in snap_a_v3["case_evidence"]["pinned_upstream_identities"]["nodes"]

        # Atomic rollback while v3 is UNUSED -> cleanly restores v2 as default head
        rb_req = {"request_id": str(uuid4()), "dry_run": False}
        r_rb = client.post(
            f"/api/workflows/{wid}/cases/versions/{v3_vid}/rollback-reanchor",
            json=rb_req,
            headers=OP_HEADERS,
        )
        assert r_rb.status_code == 200, r_rb.text
        assert r_rb.json()["restored_head_version_id"] == v2_vid
        assert r_rb.json()["physical_bytes_deleted"] == 0
        default_versions = client.get(f"/api/workflows/{wid}/cases?all_versions=false").json()[
            "versions"
        ]
        assert default_versions[0]["version_id"] == v2_vid

        # Re-apply v3 so we can verify UI continuity & post-execution rollback refusal
        r_commit2 = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor",
            json={**commit_payload, "request_id": str(uuid4())},
            headers=OP_HEADERS,
        )
        assert r_commit2.status_code == 200, r_commit2.text
        v3_vid = r_commit2.json()["new_version_id"]
        s3_a = next(
            c["snapshot_id"]
            for c in r_commit2.json()["cases"]
            if c["case_id"] == setup["case_a"]["case_id"]
        )

        # Old frontend / CLI (WITHOUT reuse_pinned_head_if_unchanged) on reanchored head v3
        # MUST ALSO stay on v3 (never silently regress to v2!).
        old_ui_batch = str(uuid4())
        r_old_ui = client.post(
            f"/api/workflows/{wid}/cases/{setup['case_b']['case_id']}/nodes/render_zv_8875/run",
            json={
                "batch_id": old_ui_batch,
                "case_revision": setup["case_b"]["revision"],
                "expected_draft_updated_ts": draft_ts,
            },
        )
        assert r_old_ui.status_code == 202, r_old_ui.text
        assert r_old_ui.json()["attempts"][0]["version_id"] == v3_vid
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            b_old = client.get(f"/api/workflows/{wid}/cases/batches/{old_ui_batch}").json()
            if b_old["attempts"][0]["state"] not in {"queued", "running", "recovering"}:
                break
            time.sleep(0.05)
        assert b_old["attempts"][0]["state"] == "done", b_old

        # UI unchanged-canvas click (reuse_pinned_head_if_unchanged=True, version_id=None) -> stays on v3!
        ui_batch = str(uuid4())
        r_ui = client.post(
            f"/api/workflows/{wid}/cases/{setup['case_a']['case_id']}/nodes/render_zv_8875/run",
            json={
                "batch_id": ui_batch,
                "case_revision": setup["case_a"]["revision"],
                "expected_draft_updated_ts": draft_ts,
                "reuse_pinned_head_if_unchanged": True,
            },
        )
        assert r_ui.status_code == 202, r_ui.text
        assert r_ui.json()["attempts"][0]["version_id"] == v3_vid
        # Wait terminal
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            b = client.get(f"/api/workflows/{wid}/cases/batches/{ui_batch}").json()
            if b["attempts"][0]["state"] not in {"queued", "running", "recovering"}:
                break
            time.sleep(0.05)
        assert b["attempts"][0]["state"] == "done", b
        assert b["attempts"][0]["snapshot_id"] == s3_a

        # Post-execution rollback MUST fail closed with 409!
        r_rb_blocked = client.post(
            f"/api/workflows/{wid}/cases/versions/{v3_vid}/rollback-reanchor",
            json={"request_id": str(uuid4()), "dry_run": True},
            headers=OP_HEADERS,
        )
        assert r_rb_blocked.status_code == 409, r_rb_blocked.text

        # Edited canvas WITHOUT pin params -> 409 pinned_identity_drop_risk!
        edited_wf = client.post(
            "/api/workflows",
            json={
                "workflow_id": wid,
                "name": "main-canvas",
                "base_updated_ts": draft_ts,
                "graph": _graph(
                    include_render_zv=True, include_extract_cam=True, extra_unpinned_pi4=True
                ).model_dump(mode="json"),
            },
        ).json()
        r_drop = client.post(
            f"/api/workflows/{wid}/cases/{setup['case_a']['case_id']}/nodes/extract_cam/run",
            json={
                "batch_id": str(uuid4()),
                "case_revision": setup["case_a"]["revision"],
                "expected_draft_updated_ts": edited_wf["updated_ts"],
                "reuse_pinned_head_if_unchanged": True,
            },
        )
        assert r_drop.status_code == 409, r_drop.text
        detail = r_drop.json()["detail"]
        assert detail["code"] == "pinned_identity_drop_risk"
        assert detail["base_version_id"] == v3_vid
        assert "pi4_track" in detail["affected_node_ids"]

        # Whole-graph POST /cases/batches with version_id=None on edited canvas -> 409 pinned_identity_drop_risk!
        r_batch_drop = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={
                "batch_id": str(uuid4()),
                "version_id": None,
                "case_ids": [setup["case_a"]["case_id"]],
                "mode": "incremental",
            },
        )
        assert r_batch_drop.status_code == 409, r_batch_drop.text
        assert r_batch_drop.json()["detail"]["code"] == "pinned_identity_drop_risk"

        # Re-submitting with inherit_unrun_identities_from_version_id=v3 + preserve_unrun_sibling_identities=True succeeds!
        v4_batch = str(uuid4())
        r_v4 = client.post(
            f"/api/workflows/{wid}/cases/{setup['case_a']['case_id']}/nodes/extract_cam/run",
            json={
                "batch_id": v4_batch,
                "case_revision": setup["case_a"]["revision"],
                "expected_draft_updated_ts": edited_wf["updated_ts"],
                "inherit_unrun_identities_from_version_id": v3_vid,
                "preserve_unrun_sibling_identities": True,
            },
        )
        assert r_v4.status_code == 202, r_v4.text
        v4_vid = r_v4.json()["attempts"][0]["version_id"]
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            b4 = client.get(f"/api/workflows/{wid}/cases/batches/{v4_batch}").json()
            if b4["attempts"][0]["state"] not in {"queued", "running", "recovering"}:
                break
            time.sleep(0.05)
        assert b4["attempts"][0]["state"] == "done", b4
        # Verify sibling Case B carried forward all 4 unaffected nodes (incl. pinned pi4_track + export_zv)
        # into v4, while rewired render_zv_8875 (whose camera input switched from cam_8875 to extract_cam) was cleanly invalidated!
        cases_after_v4 = client.get(f"/api/workflows/{wid}/cases?all_versions=true").json()
        sync_b_v4 = next(
            a
            for a in cases_after_v4["attempts"]
            if a["case_id"] == setup["case_b"]["case_id"]
            and a["version_id"] == v4_vid
            and a["snapshot_id"]
        )
        assert sync_b_v4["inherited_nodes"] == 4, sync_b_v4
        snap_b_v4 = client.get(f"/api/snapshots/{sync_b_v4['snapshot_id']}").json()
        b_v4_nodes = {j["graph_node_id"] for j in snap_b_v4["jobs"] if j["parent_job_id"] is None}
        assert {"src", "pi4_track", "export_zv", "cam_8875"} == b_v4_nodes

        # Verify v4 (normal pinned head, is_reanchored=False):
        # 1) New frontend (reuse_pinned_head_if_unchanged=True) reuses v4 seamlessly.
        # 2) Old un-rebuilt frontend (reuse_pinned_head_if_unchanged=False) fails closed with 409 pinned_identity_drop_risk!
        r_v4_old_ui = client.post(
            f"/api/workflows/{wid}/cases/{setup['case_b']['case_id']}/nodes/extract_cam/run",
            json={
                "batch_id": str(uuid4()),
                "case_revision": setup["case_b"]["revision"],
                "expected_draft_updated_ts": edited_wf["updated_ts"],
            },
        )
        assert r_v4_old_ui.status_code == 409, r_v4_old_ui.text
        assert r_v4_old_ui.json()["detail"]["code"] == "pinned_identity_drop_risk"
        assert r_v4_old_ui.json()["detail"]["base_version_id"] == v4_vid

        v4_new_ui_batch = str(uuid4())
        r_v4_new_ui = client.post(
            f"/api/workflows/{wid}/cases/{setup['case_b']['case_id']}/nodes/extract_cam/run",
            json={
                "batch_id": v4_new_ui_batch,
                "case_revision": setup["case_b"]["revision"],
                "expected_draft_updated_ts": edited_wf["updated_ts"],
                "reuse_pinned_head_if_unchanged": True,
            },
        )
        assert r_v4_new_ui.status_code == 202, r_v4_new_ui.text
        assert r_v4_new_ui.json()["attempts"][0]["version_id"] == v4_vid
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            b4_new = client.get(f"/api/workflows/{wid}/cases/batches/{v4_new_ui_batch}").json()
            if b4_new["attempts"][0]["state"] not in {"queued", "running", "recovering"}:
                break
            time.sleep(0.05)
        assert b4_new["attempts"][0]["state"] == "done", b4_new


def test_reanchor_never_resurrects_deleted_or_dead_handles(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RUN_MAINTENANCE_TOKEN", OP_TOKEN)
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)
    dead_handles: set[str] = set()
    _install_live_handle_shim(monkeypatch, dead_handles)

    db_path = tmp_path / "hololab.sqlite"
    app = create_app(db_path=db_path)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "main-canvas",
                "graph": _graph(extra_unpinned_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        v1_vid = setup["base_vid"]
        v2_vid, draft_ts, snap_v2 = _create_broken_v2_split_truth(
            client, wid, wf["updated_ts"], live_shas, setup
        )

        # Tombstone Case A's pi4_track handle in DB, and mark Case B's pi4_track handle "dead" on node.
        snap_a = client.get(f"/api/snapshots/{setup['case_a']['snapshot_id']}").json()
        snap_b = client.get(f"/api/snapshots/{setup['case_b']['snapshot_id']}").json()
        pi4_a_hid = next(j for j in snap_a["jobs"] if j["graph_node_id"] == "pi4_track")[
            "output_handles"
        ]["tracked_segment"]
        pi4_b_hid = next(j for j in snap_b["jobs"] if j["graph_node_id"] == "pi4_track")[
            "output_handles"
        ]["tracked_segment"]

        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE handles SET deleted_ts=? WHERE handle_id=?", (time.time(), pi4_a_hid))
        conn.commit()
        conn.close()
        dead_handles.add(pi4_b_hid)

        all_sources = _build_all_case_sources(client, wid, v1_vid, v2_vid, setup, snap_v2)
        for item in all_sources:
            if item["case_id"] == setup["case_a"]["case_id"]:
                item["node_source_overrides"] = {"cam_8875": snap_v2[setup["case_a"]["case_id"]]}
        payload = {
            "request_id": str(uuid4()),
            "expected_head_version_id": v2_vid,
            "expected_draft_updated_ts": draft_ts,
            "target_graph_version_id": v2_vid,
            "pin_source_version_id": v1_vid,
            "case_sources": all_sources,
            "verify_handles_on_node": True,
            "dry_run": True,
        }
        r = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor", json=payload, headers=OP_HEADERS
        )
        assert r.status_code == 200, r.text
        by_cid = {c["case_id"]: c for c in r.json()["cases"]}
        # Both Case A (DB deleted_ts) and Case B (disk dead) MUST reject pi4_track AND its downstream export_zv!
        assert (
            by_cid[setup["case_a"]["case_id"]]["inherited_node_count"] == 2
        )  # only src + cam_8875
        assert "pi4_track" in by_cid[setup["case_a"]["case_id"]]["rejected_nodes"]
        assert "export_zv" in by_cid[setup["case_a"]["case_id"]]["rejected_nodes"]
        assert (
            by_cid[setup["case_b"]["case_id"]]["inherited_node_count"] == 2
        )  # only src + cam_8875
        assert "pi4_track" in by_cid[setup["case_b"]["case_id"]]["rejected_nodes"]
        assert "export_zv" in by_cid[setup["case_b"]["case_id"]]["rejected_nodes"]

        # dry_run=False with rejected_nodes MUST fail closed with 409 unless allow_partial_reanchor=True!
        r_commit_rej = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor",
            json={**payload, "dry_run": False},
            headers=OP_HEADERS,
        )
        assert r_commit_rej.status_code == 409, r_commit_rej.text
        assert r_commit_rej.json()["detail"]["code"] == "reanchor_rejected_nodes"

        # Cross-branch input_handles_json mismatch & missing-ancestor propagation check:
        # Remove Case A's dead handle tombstones by creating a fresh mismatch on export_zv's input_handles_json.
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE handles SET deleted_ts=NULL WHERE handle_id=?", (pi4_a_hid,))
        exp_a_jid = next(j for j in snap_a["jobs"] if j["graph_node_id"] == "export_zv")["job_id"]
        conn.execute(
            "UPDATE jobs SET input_handles_json=? WHERE job_id=?",
            ('{"state":"00000000-0000-0000-0000-000000000000"}', exp_a_jid),
        )
        # Also remove src from Case B's v1 snapshot_jobs (missing upstream ancestor) -> pi4_track & export_zv rejected!
        conn.execute(
            "DELETE FROM snapshot_jobs WHERE snapshot_id=? AND graph_node_id='src'",
            (setup["case_b"]["snapshot_id"],),
        )
        conn.commit()
        conn.close()
        dead_handles.clear()

        r_wire = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor", json=payload, headers=OP_HEADERS
        )
        assert r_wire.status_code == 200, r_wire.text
        by_cid2 = {c["case_id"]: c for c in r_wire.json()["cases"]}
        assert "export_zv" in by_cid2[setup["case_a"]["case_id"]]["rejected_nodes"]
        assert (
            "cross-branch input handle mismatch"
            in by_cid2[setup["case_a"]["case_id"]]["rejected_nodes"]["export_zv"]
        )
        assert "pi4_track" in by_cid2[setup["case_b"]["case_id"]]["rejected_nodes"]
        assert (
            "missing or rejected required upstream ancestor"
            in by_cid2[setup["case_b"]["case_id"]]["rejected_nodes"]["pi4_track"]
        )
        assert "export_zv" in by_cid2[setup["case_b"]["case_id"]]["rejected_nodes"]


def test_reanchor_http_validation_and_batch_idempotency(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RUN_MAINTENANCE_TOKEN", OP_TOKEN)
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)
    _install_live_handle_shim(monkeypatch, set())

    app = create_app(db_path=tmp_path / "hololab.sqlite")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "main-canvas",
                "graph": _graph(extra_unpinned_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        v1_vid = setup["base_vid"]
        v2_vid, draft_ts, snap_v2 = _create_broken_v2_split_truth(
            client, wid, wf["updated_ts"], live_shas, setup
        )

        # Malformed JSON & bad Pydantic schema MUST return 422 (never 500)!
        for url in (
            f"/api/workflows/{wid}/cases/versions/reanchor",
            f"/api/workflows/{wid}/cases/versions/{v2_vid}/rollback-reanchor",
        ):
            r_bad_json = client.post(
                url,
                content="{not-valid-json",
                headers={**OP_HEADERS, "Content-Type": "application/json"},
            )
            assert r_bad_json.status_code == 422, (url, r_bad_json.status_code, r_bad_json.text)
            r_bad_schema = client.post(url, json={"request_id": "not-a-uuid"}, headers=OP_HEADERS)
            assert r_bad_schema.status_code == 422, (
                url,
                r_bad_schema.status_code,
                r_bad_schema.text,
            )

        # Commit v3, then verify /cases/batches idempotency key distinguishes allow_drop_pinned_identities.
        all_sources = _build_all_case_sources(client, wid, v1_vid, v2_vid, setup, snap_v2)
        for item in all_sources:
            if item["case_id"] == setup["case_a"]["case_id"]:
                item["node_source_overrides"] = {"cam_8875": snap_v2[setup["case_a"]["case_id"]]}
        r_v3 = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor",
            json={
                "request_id": str(uuid4()),
                "expected_head_version_id": v2_vid,
                "expected_draft_updated_ts": draft_ts,
                "target_graph_version_id": v2_vid,
                "pin_source_version_id": v1_vid,
                "case_sources": all_sources,
                "verify_handles_on_node": True,
                "dry_run": False,
            },
            headers=OP_HEADERS,
        )
        assert r_v3.status_code == 200, r_v3.text

        batch_id = str(uuid4())
        r_b1 = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={
                "batch_id": batch_id,
                "version_id": None,
                "case_ids": [setup["case_a"]["case_id"]],
                "mode": "incremental",
                "allow_drop_pinned_identities": True,
            },
        )
        assert r_b1.status_code == 202, r_b1.text
        # Reusing the same batch_id with allow_drop_pinned_identities=False MUST return 409!
        r_b_conflict = client.post(
            f"/api/workflows/{wid}/cases/batches",
            json={
                "batch_id": batch_id,
                "version_id": None,
                "case_ids": [setup["case_a"]["case_id"]],
                "mode": "incremental",
                "allow_drop_pinned_identities": False,
            },
        )
        assert r_b_conflict.status_code == 409, r_b_conflict.text


def test_reanchor_input_handles_missing_and_non_string_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLOLAB_RUN_MAINTENANCE_TOKEN", OP_TOKEN)
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)
    _install_live_handle_shim(monkeypatch, set())

    db_path = tmp_path / "hololab.sqlite"
    app = create_app(db_path=db_path)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "main-canvas",
                "graph": _graph(extra_unpinned_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        v1_vid = setup["base_vid"]
        v2_vid, draft_ts, snap_v2 = _create_broken_v2_split_truth(
            client, wid, wf["updated_ts"], live_shas, setup
        )

        snap_a = client.get(f"/api/snapshots/{setup['case_a']['snapshot_id']}").json()
        pi4_a_jid = next(j for j in snap_a["jobs"] if j["graph_node_id"] == "pi4_track")["job_id"]

        all_sources = _build_all_case_sources(client, wid, v1_vid, v2_vid, setup, snap_v2)
        for item in all_sources:
            if item["case_id"] == setup["case_a"]["case_id"]:
                item["node_source_overrides"] = {"cam_8875": snap_v2[setup["case_a"]["case_id"]]}
        payload = {
            "request_id": str(uuid4()),
            "expected_head_version_id": v2_vid,
            "expected_draft_updated_ts": draft_ts,
            "target_graph_version_id": v2_vid,
            "pin_source_version_id": v1_vid,
            "case_sources": all_sources,
            "verify_handles_on_node": True,
            "dry_run": True,
        }

        # Every malformed/missing input_handles_json variant on pi4_track MUST reject pi4_track AND downstream export_zv!
        for bad_json in ("{}", '{"segment": 123}', '{"segment": ""}', '{"segment": ["uuid"]}'):
            conn = sqlite3.connect(db_path)
            conn.execute(
                "UPDATE jobs SET input_handles_json=? WHERE job_id=?", (bad_json, pi4_a_jid)
            )
            conn.commit()
            conn.close()
            r = client.post(
                f"/api/workflows/{wid}/cases/versions/reanchor",
                json={**payload, "request_id": str(uuid4())},
                headers=OP_HEADERS,
            )
            assert r.status_code == 200, (bad_json, r.text)
            c_a = next(c for c in r.json()["cases"] if c["case_id"] == setup["case_a"]["case_id"])
            assert "pi4_track" in c_a["rejected_nodes"], (bad_json, c_a)
            assert "missing or invalid recorded input handle" in c_a["rejected_nodes"]["pi4_track"]
            assert "export_zv" in c_a["rejected_nodes"], (bad_json, c_a)
            assert c_a["inherited_node_count"] == 2


def test_reanchor_real_ws_handle_check_rpc_and_timeout(tmp_path, monkeypatch):
    """Exercise the REAL art.check_handles_live WS protocol round-trip (encode/decode/chunking/timeout)."""
    monkeypatch.setenv("HOLOLAB_RUN_MAINTENANCE_TOKEN", OP_TOKEN)
    assert cr.REANCHOR_HANDLE_CHECK_TIMEOUT_S >= 30.0
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)

    app = create_app(db_path=tmp_path / "hololab.sqlite")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "main-canvas",
                "graph": _graph(extra_unpinned_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        v1_vid = setup["base_vid"]
        v2_vid, draft_ts, snap_v2 = _create_broken_v2_split_truth(
            client, wid, wf["updated_ts"], live_shas, setup
        )

        all_sources = _build_all_case_sources(client, wid, v1_vid, v2_vid, setup, snap_v2)
        for item in all_sources:
            if item["case_id"] == setup["case_a"]["case_id"]:
                item["node_source_overrides"] = {"cam_8875": snap_v2[setup["case_a"]["case_id"]]}
        payload = {
            "request_id": str(uuid4()),
            "expected_head_version_id": v2_vid,
            "expected_draft_updated_ts": draft_ts,
            "target_graph_version_id": v2_vid,
            "pin_source_version_id": v1_vid,
            "case_sources": all_sources,
            "verify_handles_on_node": True,
            "dry_run": True,
        }

        # Wire a real protocol-level responder on NodeSession.ws.send_text (NO monkeypatch of art.check_handles_live!).
        chunk_sizes: list[int] = []
        drop_replies = False
        session = app.state.registry.get_session("node-1")

        async def real_ws_send_text(frame: str) -> None:
            env, req = decode_envelope(frame)
            assert env.kind == "handle_check_req"
            chunk_sizes.append(len(req.handles))
            if drop_replies:
                return
            resp = HandleCheckResp(
                req_id=req.req_id,
                results=[
                    HandleCheckResult(handle_id=item.handle_id, state="alive")
                    for item in req.handles
                ],
            )
            fut = app.state.pending_handle_checks.pop(req.req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(resp.model_dump())

        session.ws.send_text = real_ws_send_text
        # Force multi-chunk RPC dispatch (8 handles across 2 Cases -> 4 chunks of 2).
        monkeypatch.setattr(cr, "REANCHOR_HANDLE_CHECK_CHUNK_SIZE", 2)

        r_ok = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor", json=payload, headers=OP_HEADERS
        )
        assert r_ok.status_code == 200, r_ok.text
        assert len(chunk_sizes) >= 4 and max(chunk_sizes) <= 2, chunk_sizes
        assert sum(chunk_sizes) == 8
        by_cid = {c["case_id"]: c for c in r_ok.json()["cases"]}
        assert by_cid[setup["case_a"]["case_id"]]["inherited_node_count"] == 4
        assert by_cid[setup["case_b"]["case_id"]]["inherited_node_count"] == 4

        # Simulate node RPC timeout -> dry_run=True reports 0 inherited; dry_run=False fails closed with 409!
        drop_replies = True
        monkeypatch.setattr(cr, "REANCHOR_HANDLE_CHECK_TIMEOUT_S", 0.05)
        r_to_dry = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor",
            json={**payload, "request_id": str(uuid4()), "dry_run": True},
            headers=OP_HEADERS,
        )
        assert r_to_dry.status_code == 200, r_to_dry.text
        assert all(c["inherited_node_count"] == 0 for c in r_to_dry.json()["cases"])
        r_to_commit = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor",
            json={**payload, "request_id": str(uuid4()), "dry_run": False},
            headers=OP_HEADERS,
        )
        assert r_to_commit.status_code == 409, r_to_commit.text
        assert r_to_commit.json()["detail"]["code"] == "reanchor_node_unavailable"


def test_handle_verify_node_rpc_positive_and_negative_counterexamples(tmp_path):
    """Exercise REAL NodeRuntime._handle_check_req + verify_handle_content on disk."""
    import asyncio
    from types import SimpleNamespace

    from PIL import Image

    from hololab.node.runtime import NodeRuntime
    from hololab.protocol import HandleCheckItem, HandleCheckReq

    # Construct a minimal NodeRuntime-compatible instance using its real _resolve_existing/_classify/_handle_check_req.
    sent: list[tuple[str, object]] = []

    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    outside_root = tmp_path / "outside_untrusted"
    outside_root.mkdir()
    workflows_root = tmp_path / "trusted_workflows"
    workflows_root.mkdir()

    class _MinimalNode(NodeRuntime):
        def __init__(self, ws, wf):
            self._config = SimpleNamespace(
                workspace_root=str(ws),
                legacy_workspace_roots=[],
                effective_legacy_workspace_roots=[],
                library_root=None,
                workflows_dir=str(wf),
            )

        async def _send(self, kind, payload):
            sent.append((kind, payload))

    node = _MinimalNode(ws_root, workflows_root)

    # 1. Valid .hololab-done dir (non-empty) vs emptied .hololab-done dir vs broken child symlink
    d_done_ok = ws_root / "done_ok"
    d_done_ok.mkdir()
    (d_done_ok / ".hololab-done").touch()
    (d_done_ok / "payload.bin").write_bytes(b"ok")

    d_done_empty = ws_root / "done_empty"
    d_done_empty.mkdir()
    (d_done_empty / ".hololab-done").touch()

    d_done_broken_child = ws_root / "done_broken_child"
    d_done_broken_child.mkdir()
    (d_done_broken_child / ".hololab-done").touch()
    (d_done_broken_child / "dangling").symlink_to(ws_root / "does_not_exist")

    # 2. Valid colmap4d symlink view vs missing points3D.bin vs broken symlink vs broken images/ symlink
    #    vs .hololab-done with broken colmap4d vs non-symlink when expect_symlink=True
    d_col4d_ok = ws_root / "col4d_ok"
    (d_col4d_ok / "images").mkdir(parents=True)
    for fn in ("cameras.bin", "images.bin", "points3D.bin"):
        (d_col4d_ok / fn).write_bytes(b"data")
    (d_col4d_ok / "manifest.json").write_text('{"version": 2}', encoding="utf-8")
    (d_col4d_ok / "images" / "f0.jpg").write_bytes(b"img")
    link_ok = ws_root / "get_idx_ok"
    link_ok.symlink_to(d_col4d_ok)

    d_col4d_missing = ws_root / "col4d_missing_pts"
    (d_col4d_missing / "images").mkdir(parents=True)
    for fn in ("cameras.bin", "images.bin"):
        (d_col4d_missing / fn).write_bytes(b"data")
    (d_col4d_missing / "manifest.json").write_text('{"version": 2}', encoding="utf-8")
    (d_col4d_missing / "images" / "f0.jpg").write_bytes(b"img")

    d_col4d_done_broken = ws_root / "col4d_done_broken"
    d_col4d_done_broken.mkdir()
    (d_col4d_done_broken / ".hololab-done").touch()
    (d_col4d_done_broken / "manifest.json").write_text('{"version": 2}', encoding="utf-8")

    d_col4d_broken_img_link = ws_root / "col4d_broken_img_link"
    (d_col4d_broken_img_link / "images").mkdir(parents=True)
    for fn in ("cameras.bin", "images.bin", "points3D.bin"):
        (d_col4d_broken_img_link / fn).write_bytes(b"data")
    (d_col4d_broken_img_link / "manifest.json").write_text('{"version": 2}', encoding="utf-8")
    (d_col4d_broken_img_link / "images" / "f0.jpg").symlink_to(ws_root / "no_such_img.jpg")

    link_broken = ws_root / "get_idx_broken"
    link_broken.symlink_to(ws_root / "nonexistent_target")

    # 3. Valid arrayed<image> vs corrupted image file
    d_img_ok = ws_root / "img_arr_ok"
    d_img_ok.mkdir()
    Image.new("RGB", (4, 4), color=(10, 20, 30)).save(d_img_ok / "p_0000.png")

    d_img_bad = ws_root / "img_arr_bad"
    d_img_bad.mkdir()
    (d_img_bad / "p_0000.png").write_bytes(b"not-a-valid-image")

    # 4. Valid video-source vs 0-byte mp4 vs mixed valid+0-byte mp4 vs authorized workflows_dir leaf symlink
    #    vs untrusted outside leaf symlink
    d_vid_ok = ws_root / "vid_ok"
    d_vid_ok.mkdir()
    (d_vid_ok / "render.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")

    d_vid_zero = ws_root / "vid_zero"
    d_vid_zero.mkdir()
    (d_vid_zero / "render.mp4").write_bytes(b"")

    d_vid_mixed_zero = ws_root / "vid_mixed_zero"
    d_vid_mixed_zero.mkdir()
    (d_vid_mixed_zero / "good.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    (d_vid_mixed_zero / "truncated.mp4").write_bytes(b"")

    trusted_mp4 = workflows_root / "input_ok.mp4"
    trusted_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    d_vid_trusted_link = ws_root / "vid_trusted_leaf_link"
    d_vid_trusted_link.mkdir()
    (d_vid_trusted_link / ".hololab-done").touch()
    (d_vid_trusted_link / "input.mp4").symlink_to(trusted_mp4)

    untrusted_mp4 = outside_root / "evil.mp4"
    untrusted_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    d_vid_evil_link = ws_root / "vid_evil_leaf_link"
    d_vid_evil_link.mkdir()
    (d_vid_evil_link / ".hololab-done").touch()
    (d_vid_evil_link / "input.mp4").symlink_to(untrusted_mp4)

    # 5. Valid point-cloud vs missing points3D.txt
    d_pc_ok = ws_root / "pc_ok"
    d_pc_ok.mkdir()
    (d_pc_ok / "points3D.txt").write_text(
        "# Number of points: 42, mean track length: 3.1\n1 0 0 0\n", encoding="utf-8"
    )

    d_pc_bad = ws_root / "pc_bad"
    d_pc_bad.mkdir()
    (d_pc_bad / "other.txt").write_text("no points here\n", encoding="utf-8")

    # 6. Valid colmap4d-images vs missing times.bin
    d_c4i_ok = ws_root / "c4i_ok"
    (d_c4i_ok / "p_0" / "images").mkdir(parents=True)
    (d_c4i_ok / "p_0" / "image_names.json").write_text('["f00000001__cam0.jpg"]', encoding="utf-8")
    (d_c4i_ok / "p_0" / "time_meta.json").write_text('{"fps": 30}', encoding="utf-8")
    (d_c4i_ok / "p_0" / "times.bin").write_bytes(b"\x01\x02\x03\x04")
    (d_c4i_ok / "p_0" / "images" / "f00000001__cam0.jpg").write_bytes(b"jpg")

    d_c4i_bad = ws_root / "c4i_bad"
    (d_c4i_bad / "p_0" / "images").mkdir(parents=True)
    (d_c4i_bad / "p_0" / "image_names.json").write_text('["f00000001__cam0.jpg"]', encoding="utf-8")
    (d_c4i_bad / "p_0" / "time_meta.json").write_text('{"fps": 30}', encoding="utf-8")
    (d_c4i_bad / "p_0" / "images" / "f00000001__cam0.jpg").write_bytes(b"jpg")

    # 7. Valid rig_timeline vs missing report.json
    d_tl_ok = ws_root / "tl_ok"
    d_tl_ok.mkdir()
    (d_tl_ok / "report.json").write_text('{"ok": true}', encoding="utf-8")
    (d_tl_ok / "exposure_timeline_zoom.html").write_text("<html></html>", encoding="utf-8")

    d_tl_bad = ws_root / "tl_bad"
    d_tl_bad.mkdir()
    (d_tl_bad / "exposure_timeline_zoom.html").write_text("<html></html>", encoding="utf-8")

    # 8. Fan-out aggregate parent: valid video-source shards vs 0-byte mp4 shard vs missing shard
    #    vs empty shard vs path-traversal expected_children (/etc/hosts, ../outside)
    d_fo_ok = ws_root / "fo_ok"
    for s in ("p_0", "p_1"):
        (d_fo_ok / s).mkdir(parents=True)
        (d_fo_ok / s / "render.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")

    d_fo_zero_mp4 = ws_root / "fo_zero_mp4"
    (d_fo_zero_mp4 / "p_0").mkdir(parents=True)
    (d_fo_zero_mp4 / "p_0" / "render.mp4").write_bytes(b"")

    d_fo_miss = ws_root / "fo_miss"
    (d_fo_miss / "p_0").mkdir(parents=True)
    (d_fo_miss / "p_0" / "render.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")

    d_fo_empty_shard = ws_root / "fo_empty_shard"
    (d_fo_empty_shard / "p_0").mkdir(parents=True)
    (d_fo_empty_shard / "p_0" / "render.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    (d_fo_empty_shard / "p_1").mkdir(parents=True)

    # 9. Security escapes: outside workspace path, top-level symlink escape to outside, multi-tag partial failure
    d_outside = outside_root / "outside_dir"
    d_outside.mkdir()
    (d_outside / ".hololab-done").touch()
    (d_outside / "data.bin").write_bytes(b"secret")

    link_escape = ws_root / "symlink_escape"
    link_escape.symlink_to(d_outside)

    # 10. Unknown custom tag without .hololab-done -> MUST be "unverifiable" (NEVER relaxed!)
    d_unverif = ws_root / "unknown_tag_dir"
    d_unverif.mkdir()
    (d_unverif / "mystery.dat").write_bytes(b"123")

    items = [
        HandleCheckItem(
            handle_id="done_ok",
            path=str(d_done_ok),
            storage="dir",
            verify_content=True,
            tags=["custom"],
        ),
        HandleCheckItem(
            handle_id="done_empty",
            path=str(d_done_empty),
            storage="dir",
            verify_content=True,
            tags=["custom"],
        ),
        HandleCheckItem(
            handle_id="done_broken_child",
            path=str(d_done_broken_child),
            storage="dir",
            verify_content=True,
            tags=["custom"],
        ),
        HandleCheckItem(
            handle_id="col4d_link_ok",
            path=str(link_ok),
            storage="dir",
            verify_content=True,
            tags=["colmap4d"],
            expect_symlink=True,
        ),
        HandleCheckItem(
            handle_id="not_a_symlink",
            path=str(d_col4d_ok),
            storage="dir",
            verify_content=True,
            tags=["colmap4d"],
            expect_symlink=True,
        ),
        HandleCheckItem(
            handle_id="col4d_missing",
            path=str(d_col4d_missing),
            storage="dir",
            verify_content=True,
            tags=["colmap4d"],
        ),
        HandleCheckItem(
            handle_id="col4d_done_broken",
            path=str(d_col4d_done_broken),
            storage="dir",
            verify_content=True,
            tags=["colmap4d"],
        ),
        HandleCheckItem(
            handle_id="col4d_broken_img_link",
            path=str(d_col4d_broken_img_link),
            storage="dir",
            verify_content=True,
            tags=["colmap4d"],
        ),
        HandleCheckItem(
            handle_id="link_broken",
            path=str(link_broken),
            storage="dir",
            verify_content=True,
            tags=["colmap4d"],
            expect_symlink=True,
        ),
        HandleCheckItem(
            handle_id="img_ok",
            path=str(d_img_ok),
            storage="dir",
            verify_content=True,
            tags=["image"],
            array_depth=1,
        ),
        HandleCheckItem(
            handle_id="img_bad",
            path=str(d_img_bad),
            storage="dir",
            verify_content=True,
            tags=["image"],
            array_depth=1,
        ),
        HandleCheckItem(
            handle_id="vid_ok",
            path=str(d_vid_ok),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
        ),
        HandleCheckItem(
            handle_id="vid_zero",
            path=str(d_vid_zero),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
        ),
        HandleCheckItem(
            handle_id="vid_mixed_zero",
            path=str(d_vid_mixed_zero),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
        ),
        HandleCheckItem(
            handle_id="vid_trusted_link",
            path=str(d_vid_trusted_link),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
        ),
        HandleCheckItem(
            handle_id="vid_evil_link",
            path=str(d_vid_evil_link),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
        ),
        HandleCheckItem(
            handle_id="pc_ok",
            path=str(d_pc_ok),
            storage="dir",
            verify_content=True,
            tags=["point-cloud"],
        ),
        HandleCheckItem(
            handle_id="pc_bad",
            path=str(d_pc_bad),
            storage="dir",
            verify_content=True,
            tags=["point-cloud"],
        ),
        HandleCheckItem(
            handle_id="c4i_ok",
            path=str(d_c4i_ok),
            storage="dir",
            verify_content=True,
            tags=["colmap4d-images"],
            array_depth=1,
        ),
        HandleCheckItem(
            handle_id="c4i_bad",
            path=str(d_c4i_bad),
            storage="dir",
            verify_content=True,
            tags=["colmap4d-images"],
            array_depth=1,
        ),
        HandleCheckItem(
            handle_id="tl_ok",
            path=str(d_tl_ok),
            storage="dir",
            verify_content=True,
            tags=["rig_timeline"],
        ),
        HandleCheckItem(
            handle_id="tl_bad",
            path=str(d_tl_bad),
            storage="dir",
            verify_content=True,
            tags=["rig_timeline"],
        ),
        HandleCheckItem(
            handle_id="fo_ok",
            path=str(d_fo_ok),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
            array_depth=1,
            expected_children=["p_0", "p_1"],
        ),
        HandleCheckItem(
            handle_id="fo_zero_mp4",
            path=str(d_fo_zero_mp4),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
            array_depth=1,
            expected_children=["p_0"],
        ),
        HandleCheckItem(
            handle_id="fo_miss",
            path=str(d_fo_miss),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
            array_depth=1,
            expected_children=["p_0", "p_1"],
        ),
        HandleCheckItem(
            handle_id="fo_empty_shard",
            path=str(d_fo_empty_shard),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
            array_depth=1,
            expected_children=["p_0", "p_1"],
        ),
        HandleCheckItem(
            handle_id="trav_abs",
            path=str(d_fo_ok),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
            array_depth=1,
            expected_children=["/etc/hosts"],
        ),
        HandleCheckItem(
            handle_id="trav_dotdot",
            path=str(d_fo_ok),
            storage="dir",
            verify_content=True,
            tags=["video-source"],
            array_depth=1,
            expected_children=["../done_ok"],
        ),
        HandleCheckItem(
            handle_id="outside_path",
            path=str(d_outside),
            storage="dir",
            verify_content=True,
            tags=["custom"],
        ),
        HandleCheckItem(
            handle_id="symlink_escape",
            path=str(link_escape),
            storage="dir",
            verify_content=True,
            tags=["custom"],
        ),
        HandleCheckItem(
            handle_id="multi_tag_fail",
            path=str(d_vid_ok),
            storage="dir",
            verify_content=True,
            tags=["video-source", "point-cloud"],
        ),
        HandleCheckItem(
            handle_id="unverif",
            path=str(d_unverif),
            storage="dir",
            verify_content=True,
            tags=["some-unknown-tag"],
        ),
    ]

    asyncio.run(node._handle_check_req(HandleCheckReq(req_id="req-1", handles=items)))
    assert len(sent) == 1 and sent[0][0] == "handle_check_resp"
    by_id = {r.handle_id: r for r in sent[0][1].results}

    # Positive cases pass content verification while preserving honest `state`
    for ok_id in (
        "done_ok",
        "col4d_link_ok",
        "img_ok",
        "vid_ok",
        "vid_trusted_link",
        "pc_ok",
        "c4i_ok",
        "tl_ok",
        "fo_ok",
    ):
        assert by_id[ok_id].content_status == "verified", (ok_id, by_id[ok_id])
    assert by_id["done_ok"].state == "alive"
    assert by_id["vid_ok"].state == "incomplete"  # NEVER relaxed to "alive"!

    # ALL negative & security counterexamples MUST be rejected as "invalid"
    for bad_id in (
        "done_empty",
        "done_broken_child",
        "not_a_symlink",
        "col4d_missing",
        "col4d_done_broken",
        "col4d_broken_img_link",
        "link_broken",
        "img_bad",
        "vid_zero",
        "vid_mixed_zero",
        "vid_evil_link",
        "pc_bad",
        "c4i_bad",
        "tl_bad",
        "fo_zero_mp4",
        "fo_miss",
        "fo_empty_shard",
        "trav_abs",
        "trav_dotdot",
        "outside_path",
        "symlink_escape",
        "multi_tag_fail",
    ):
        assert by_id[bad_id].content_status == "invalid", (bad_id, by_id[bad_id])
    assert by_id["link_broken"].state == "dead"

    # Unknown-tag non-marker dir is explicitly "unverifiable" (NEVER relaxed!)
    assert by_id["unverif"].state == "incomplete"
    assert by_id["unverif"].content_status == "unverifiable"


def test_reanchor_fanout_missing_shard_and_unverifiable_node_fail_closed(tmp_path, monkeypatch):
    """Verify DB fan-out shard mismatch, unverifiable content, and legacy incomplete nodes ALL fail closed."""
    monkeypatch.setenv("HOLOLAB_RUN_MAINTENANCE_TOKEN", OP_TOKEN)
    live_shas = {
        "k4d/rig-capture-source": SRC_SHA,
        "k4d/pi4-segment-track": PI4_OLD_SHA,
        "k4d/ftgspp-export-k4d": EXPORT_SHA,
        "k4d/build-camera": CAM_SHA,
        "k4d/k4d-render": RENDER_SHA,
        "k4d/colmap4d-extract-single-cam": CAM_SHA,
    }
    executed: list[dict] = []
    _install_fake_runtime(monkeypatch, live_shas, executed, include_extract=True)

    # Custom responder: switch between "unverifiable" and legacy (content_status=None, state="incomplete").
    override_by_hid: dict[str, dict] = {}

    async def custom_check(app, session, handles, *, timeout_s=3.0, item_options=None):
        out = {}
        for h in handles:
            if h.handle_id in override_by_hid:
                out[h.handle_id] = {"handle_id": h.handle_id, **override_by_hid[h.handle_id]}
            else:
                out[h.handle_id] = {
                    "handle_id": h.handle_id,
                    "state": "alive",
                    "content_status": "verified",
                    "content_reason": "ok",
                }
        return out

    monkeypatch.setattr(art, "check_handles_live", custom_check)

    db_path = tmp_path / "hololab.sqlite"
    app = create_app(db_path=db_path)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _register_fake_node(app, tmp_path, include_extract=True)
        wf = client.post(
            "/api/workflows",
            json={
                "name": "main-canvas",
                "graph": _graph(extra_unpinned_pi4=True).model_dump(mode="json"),
            },
        ).json()
        wid = wf["workflow_id"]
        setup = _setup_two_case_base(client, wid, executed)
        v1_vid = setup["base_vid"]
        v2_vid, draft_ts, snap_v2 = _create_broken_v2_split_truth(
            client, wid, wf["updated_ts"], live_shas, setup
        )

        snap_a = client.get(f"/api/snapshots/{setup['case_a']['snapshot_id']}").json()
        snap_b = client.get(f"/api/snapshots/{setup['case_b']['snapshot_id']}").json()
        pi4_a_job = next(j for j in snap_a["jobs"] if j["graph_node_id"] == "pi4_track")
        pi4_b_job = next(j for j in snap_b["jobs"] if j["graph_node_id"] == "pi4_track")
        pi4_a_hid = pi4_a_job["output_handles"]["tracked_segment"]
        pi4_b_hid = pi4_b_job["output_handles"]["tracked_segment"]

        all_sources = _build_all_case_sources(client, wid, v1_vid, v2_vid, setup, snap_v2)
        for item in all_sources:
            if item["case_id"] == setup["case_a"]["case_id"]:
                item["node_source_overrides"] = {"cam_8875": snap_v2[setup["case_a"]["case_id"]]}
        payload = {
            "request_id": str(uuid4()),
            "expected_head_version_id": v2_vid,
            "expected_draft_updated_ts": draft_ts,
            "target_graph_version_id": v2_vid,
            "pin_source_version_id": v1_vid,
            "case_sources": all_sources,
            "verify_handles_on_node": True,
            "dry_run": True,
        }

        # 1) Case A returns content_status="unverifiable"; Case B returns legacy state="incomplete" (no content_status).
        override_by_hid[pi4_a_hid] = {
            "state": "incomplete",
            "content_status": "unverifiable",
            "content_reason": "missing .hololab-done and no registered validator",
        }
        override_by_hid[pi4_b_hid] = {"state": "incomplete"}
        r1 = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor", json=payload, headers=OP_HEADERS
        )
        assert r1.status_code == 200, r1.text
        c_a = next(c for c in r1.json()["cases"] if c["case_id"] == setup["case_a"]["case_id"])
        c_b = next(c for c in r1.json()["cases"] if c["case_id"] == setup["case_b"]["case_id"])
        assert "handle content unverifiable" in c_a["rejected_nodes"]["pi4_track"]
        assert "export_zv" in c_a["rejected_nodes"]
        assert "unverifiable_without_marker" in c_b["rejected_nodes"]["pi4_track"]
        assert "export_zv" in c_b["rejected_nodes"]

        # dry_run=False MUST fail closed with 409 reanchor_rejected_nodes!
        r1_commit = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor",
            json={**payload, "request_id": str(uuid4()), "dry_run": False},
            headers=OP_HEADERS,
        )
        assert (
            r1_commit.status_code == 409
            and r1_commit.json()["detail"]["code"] == "reanchor_rejected_nodes"
        )

        # 2) DB fan-out shard count mismatch (expected_shards=2 on Case A pi4_track with 0 child jobs)
        #    AND orphan child shard when parent expected_shards IS NULL (Case B) -> BOTH rejected!
        override_by_hid.clear()
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE jobs SET expected_shards=2 WHERE job_id=?", (pi4_a_job["job_id"],))
        conn.execute(
            "INSERT INTO jobs (job_id, snapshot_id, workflow_id, node_id, algorithm_name, algorithm_version, "
            "params_json, input_handles_json, state, created_ts, updated_ts, graph_node_id, parent_job_id, shard_element_id) "
            "VALUES (?, ?, ?, 'node-1', 'k4d/pi4-segment-track', '0.8.0+', '{}', '{}', 'done', ?, ?, 'pi4_track', ?, 'p_0')",
            (
                str(uuid4()),
                setup["case_b"]["snapshot_id"],
                wid,
                time.time(),
                time.time(),
                pi4_b_job["job_id"],
            ),
        )
        conn.commit()
        conn.close()

        r2 = client.post(
            f"/api/workflows/{wid}/cases/versions/reanchor",
            json={**payload, "request_id": str(uuid4())},
            headers=OP_HEADERS,
        )
        assert r2.status_code == 200, r2.text
        c_a2 = next(c for c in r2.json()["cases"] if c["case_id"] == setup["case_a"]["case_id"])
        c_b2 = next(c for c in r2.json()["cases"] if c["case_id"] == setup["case_b"]["case_id"])
        assert "fan-out shard count mismatch" in c_a2["rejected_nodes"]["pi4_track"]
        assert "export_zv" in c_a2["rejected_nodes"]
        assert "expected_shards=None" in c_b2["rejected_nodes"]["pi4_track"]
        assert "export_zv" in c_b2["rejected_nodes"]
