"""The node only authorizes paths, delegates to the library and transports bytes."""

import base64
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from hololab.node.file_tunnel import _allowed_path
from hololab.node.fileserver import create_fileserver_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    pytest.importorskip("colmap4d.preview")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    model = tmp_path / "w" / "workflow" / "model"
    model.mkdir(parents=True)
    (model / "cameras.txt").write_text("1 PINHOLE 640 480 500 500 320 240\n")
    (model / "images.txt").write_text("1 1 0 0 0 0 0 0 1 a.png\n\n")
    (model / "times.txt").write_text("1 1700000000000000001\n")
    (model / "time_meta.json").write_text("{}")
    (model / "points3D.txt").write_text("1 0 1 2 3 4 5 0\n2 1 2 3 4 5 6 0\n3 2 3 4 5 6 7 0\n")
    (model / "points_t.txt").write_text("1 1700000000000000001\n")
    (model / "images").mkdir()
    (model / "images" / "a.png").write_bytes(b"pixels")
    with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
        yield http


BASE = "/_format/colmap4d/w/workflow/model"


def test_metadata_and_separate_component_calls(client):
    metadata = client.get(BASE + "?part=metadata").json()["result"]
    assert metadata["images_bytes"] == 6
    assert metadata["points_bytes"] > 0
    cameras = client.get(BASE + "?part=cameras").json()["result"]
    names = {file["name"] for file in cameras["files"]}
    assert names == {"cameras.txt", "images.bin", "points3D.bin", "times.bin", "time_meta.json"}
    assert (
        base64.b64decode(next(f["base64"] for f in cameras["files"] if f["name"] == "points3D.bin"))
        == b"\0" * 8
    )
    points = client.get(BASE + "?part=points&budget=2").json()["result"]
    assert (points["total"], points["shown"]) == (3, 2)
    assert {f["name"] for f in points["files"]} == {"points3D.bin", "points_t.bin"}
    page = client.get(BASE + "?part=points&offset=1&limit=1").json()["result"]
    assert page["next_offset"] == 2
    assert client.get("/w/workflow/model/cameras.txt").status_code == 200


@pytest.mark.parametrize(
    "query", ["budget=200001", "limit=0", "offset=-1", "part=unknown", "part=cameras&limit=100001"]
)
def test_transport_bounds(client, query):
    assert client.get(BASE + "?" + query).status_code == 422


def test_missing_dependency_is_an_actionable_503(client):
    with patch("hololab.node.format_preview.import_module", side_effect=ModuleNotFoundError):
        response = client.get(BASE)
    assert response.status_code == 503
    assert "preview-colmap4d" in response.json()["detail"]


def test_path_permissions_and_missing_directory(client):
    assert client.get("/_format/colmap4d/%2Fetc").status_code == 403
    assert client.get("/_format/colmap4d/w/%2E%2E/private").status_code == 403
    assert client.get("/_format/colmap4d/missing").status_code == 404


def test_tunnel_accepts_the_adapter_but_keeps_lexical_rejections():
    assert _allowed_path(BASE)
    for path in (
        "/_format//colmap4d/w/model",
        "/w/./model",
        "/w/../model",
        "/w//model",
        "/_private/path",
        "w/model",
        "/w\\model",
    ):
        assert not _allowed_path(path)


def test_adapter_delegates_the_path_and_parameters_without_parsing(client):
    from colmap4d.preview import PreviewFiles

    with patch(
        "colmap4d.preview.preview_files",
        return_value=PreviewFiles(
            {"opaque.file": b"opaque"},
            100,
            7,
            [],
            False,
            None,
            None,
        ),
    ) as read:
        response = client.get(BASE + "?part=points&budget=7")
    assert response.status_code == 200
    args, kwargs = read.call_args
    assert isinstance(args[0], Path) and args[0].name == "model"
    assert kwargs == {"part": "points", "budget": 7, "offset": 0, "limit": None}
    assert base64.b64decode(response.json()["result"]["files"][0]["base64"]) == b"opaque"


def test_stream_points_chunks_txt_and_caches(client):
    response = client.get(BASE + "?part=points&stream=true&budget=3&chunk=2")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert response.headers["x-hololab-preview-cache"] == "miss"
    lines = [line for line in response.text.splitlines() if line.strip()]
    assert len(lines) == 2
    import json
    import struct

    chunks = [json.loads(line) for line in lines]
    assert chunks[0]["chunk_index"] == 0
    assert chunks[0]["chunk_shown"] == 2
    assert chunks[0]["shown"] == 2
    assert chunks[0]["total"] == 3
    assert chunks[0]["done"] is False
    assert chunks[1]["chunk_index"] == 1
    assert chunks[1]["chunk_shown"] == 1
    assert chunks[1]["shown"] == 3
    assert chunks[1]["done"] is True

    # Verify exact points & timestamps across streamed chunks.
    point_ids = []
    times = {}
    for ch in chunks:
        by_name = {f["name"]: base64.b64decode(f["base64"]) for f in ch["files"]}
        pts_raw = by_name["points3D.bin"]
        n = struct.unpack_from("<Q", pts_raw, 0)[0]
        for i in range(n):
            pid = struct.unpack_from("<Q", pts_raw, 8 + i * 51)[0]
            point_ids.append(pid)
        t_raw = by_name["points_t.bin"]
        nt = struct.unpack_from("<Q", t_raw, 0)[0]
        for i in range(nt):
            pid, t_ns = struct.unpack_from("<Qq", t_raw, 8 + i * 16)
            times[pid] = t_ns
    assert point_ids == [1, 2, 3]
    assert times == {1: 1700000000000000001}

    # Warm cache hit replays identical NDJSON stream.
    cached = client.get(BASE + "?part=points&stream=true&budget=3&chunk=2")
    assert cached.status_code == 200
    assert cached.headers["x-hololab-preview-cache"] == "hit"
    assert cached.text == response.text


def test_stream_points_binary_matches_non_stream_exact(tmp_path, monkeypatch):
    import json
    import struct

    pytest.importorskip("colmap4d.preview")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    model = tmp_path / "w" / "workflow" / "bin_model"
    model.mkdir(parents=True)
    (model / "cameras.txt").write_text("1 PINHOLE 640 480 500 500 320 240\n")
    (model / "images.txt").write_text("1 1 0 0 0 0 0 0 1 a.png\n\n")
    # Write 10 binary points with varying track lengths and out-of-order points_t.bin.
    pts_buf = bytearray(struct.pack("<Q", 10))
    for i in range(1, 11):
        tracks = i % 3
        pts_buf += struct.pack(
            "<QdddBBBdQ", i, float(i), float(i * 2), float(i * 3), i, i + 10, i + 20, 0.5, tracks
        )
        for t in range(tracks):
            pts_buf += struct.pack("<II", 1, t)
    (model / "points3D.bin").write_bytes(bytes(pts_buf))
    # Reverse order in points_t.bin to exercise non-aligned timestamp fallback too.
    t_buf = bytearray(struct.pack("<Q", 10))
    for i in range(10, 0, -1):
        t_buf += struct.pack("<Qq", i, i * 1_000_000)
    (model / "points_t.bin").write_bytes(bytes(t_buf))

    with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
        ref = http.get("/_format/colmap4d/w/workflow/bin_model?part=points&budget=6").json()[
            "result"
        ]
        streamed = http.get(
            "/_format/colmap4d/w/workflow/bin_model?part=points&stream=true&budget=6&chunk=2"
        )
        assert streamed.status_code == 200
        chunks = [json.loads(line) for line in streamed.text.splitlines() if line.strip()]
        assert len(chunks) == 3
        assert chunks[-1]["done"] is True
        assert chunks[-1]["shown"] == 6

        def decode_pts(files_list):
            by_name = {f["name"]: base64.b64decode(f["base64"]) for f in files_list}
            pts_raw = by_name["points3D.bin"]
            n = struct.unpack_from("<Q", pts_raw, 0)[0]
            pts = [struct.unpack_from("<QdddBBBdQ", pts_raw, 8 + i * 51) for i in range(n)]
            t_raw = by_name["points_t.bin"]
            nt = struct.unpack_from("<Q", t_raw, 0)[0]
            ts = dict(struct.unpack_from("<Qq", t_raw, 8 + i * 16) for i in range(nt))
            return pts, ts

        ref_pts, ref_ts = decode_pts(ref["files"])
        got_pts, got_ts = [], {}
        for ch in chunks:
            p, t = decode_pts(ch["files"])
            got_pts.extend(p)
            got_ts.update(t)
        assert got_pts == ref_pts
        assert got_ts == ref_ts


def test_stream_rejects_non_points_and_handles_empty_points(tmp_path, monkeypatch):
    import json
    import struct

    pytest.importorskip("colmap4d.preview")
    monkeypatch.setenv("HOLOLAB_HOME", str(tmp_path / "node-state"))
    model = tmp_path / "w" / "workflow" / "empty_pts"
    model.mkdir(parents=True)
    (model / "cameras.txt").write_text("1 PINHOLE 640 480 500 500 320 240\n")
    (model / "images.txt").write_text("1 1 0 0 0 0 0 0 1 a.png\n\n")
    (model / "points3D.bin").write_bytes(struct.pack("<Q", 0))
    with TestClient(create_fileserver_app(workspace_root=tmp_path)) as http:
        assert (
            http.get("/_format/colmap4d/w/workflow/empty_pts?part=cameras&stream=true").status_code
            == 422
        )
        r = http.get("/_format/colmap4d/w/workflow/empty_pts?part=points&stream=true")
        assert r.status_code == 200
        chunks = [json.loads(line) for line in r.text.splitlines() if line.strip()]
        assert len(chunks) == 1
        assert chunks[0]["total"] == 0
        assert chunks[0]["shown"] == 0
        assert chunks[0]["done"] is True
