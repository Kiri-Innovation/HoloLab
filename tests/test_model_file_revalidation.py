"""Raw model HTTP validation, including real TCP gateway/fileserver traffic.

Account authorization below is an isolated admission middleware, NOT a claim
that production HoloLab implements this account policy. Conditions must never
bypass whatever admission policy an installation supplies.
"""

import asyncio
import json
import os
import socket
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.testclient import TestClient
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware

from hololab.gateway import proxy
from hololab.node.file_revalidation import prepare_file_revalidation
from hololab.node.fileserver import create_fileserver_app


@pytest.fixture
def model(tmp_path):
    path = tmp_path / "model.ftgs.ply"
    path.write_bytes(b"a model with 32 bytes of content!")
    return path


@pytest.fixture
def client(model):
    with TestClient(create_fileserver_app(workspace_root=model.parent)) as client:
        yield client


def assert_private(response):
    assert "private" in response.headers["cache-control"]
    assert "no-cache" in response.headers["cache-control"]
    assert {"cookie", "authorization"} <= {
        s.strip().lower() for s in response.headers["vary"].split(",")
    }


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("condition", ["exact", "strong", "list", "wildcard"])
def test_unchanged(client, method, condition):
    first = client.get("/model.ftgs.ply")
    tag = first.headers["etag"]
    value = {"exact": tag, "strong": tag[2:], "list": f'"other,tag", {tag}', "wildcard": "*"}[
        condition
    ]
    result = client.request(method, "/model.ftgs.ply", headers={"If-None-Match": value})
    assert result.status_code == 304
    assert result.content == b""
    assert "content-length" not in result.headers
    for header in ("etag", "last-modified", "cache-control", "vary"):
        assert result.headers[header] == first.headers[header]
    assert_private(result)


@pytest.mark.parametrize(
    "value", ['"other"', 'W/"other"', "broken", '"x" garbage', '*, "x"', 'w/"x"', '"unfinished']
)
def test_inm_precedence_and_malformed(client, value):
    result = client.get(
        "/model.ftgs.ply",
        headers={
            "If-None-Match": value,
            "If-Modified-Since": "Wed, 01 Jan 2098 00:00:00 GMT",
        },
    )
    assert result.status_code == 200
    assert result.content


@pytest.mark.parametrize("replacement", [False, True])
def test_same_size_preserved_mtime_changes_revision(client, model, replacement):
    first = client.get("/model.ftgs.ply")
    st = model.stat()
    content = b"z" * st.st_size
    if replacement:
        new = model.with_name("replacement")
        new.write_bytes(content)
        os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
        new.replace(model)
    else:
        model.write_bytes(content)
        os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns))
    result = client.get(
        "/model.ftgs.ply",
        headers={
            "If-None-Match": first.headers["etag"],
            "If-Modified-Since": first.headers["last-modified"],
        },
    )
    assert result.status_code == 200
    assert result.content == content
    assert result.headers["etag"] != first.headers["etag"]


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({"Range": "bytes=0-0"}, 206),
        ({"Range": "bytes=-3"}, 206),
        ({"Range": "bytes=0-1,4-5"}, 206),
        ({"Range": "bytes=9000-"}, 416),
        ({"Range": "nonsense"}, 400),
        ({"Range": "items=0-1"}, 200),
        ({"Range": "bytes=0-0", "If-Range": '"unrelated"'}, 200),
        ({"Range": "bytes=0-0", "If-Range": "invalid-date"}, 200),
    ],
)
def test_range(client, headers, expected):
    result = client.get("/model.ftgs.ply", headers=headers)
    assert result.status_code == expected
    if headers["Range"] == "bytes=0-0" and expected == 206:
        assert len(result.content) == 1


def test_range_preconditions_and_head(client, model):
    first = client.get("/model.ftgs.ply")
    tag = first.headers["etag"]
    assert (
        client.get(
            "/model.ftgs.ply",
            headers={
                "Range": "not valid",
                "If-None-Match": tag,
            },
        ).status_code
        == 304
    )
    for if_range in (tag, tag[2:], first.headers["last-modified"]):
        result = client.get(
            "/model.ftgs.ply",
            headers={
                "Range": "bytes=0-0",
                "If-Range": if_range,
            },
        )
        assert result.status_code == 200  # Weak tag / recent date is not strong.
        assert result.content == model.read_bytes()
    head = client.head("/model.ftgs.ply", headers={"Range": "bytes=0-0"})
    assert head.status_code == 200
    assert head.content == b""
    assert int(head.headers["content-length"]) == model.stat().st_size


def test_other_preconditions(client):
    first = client.get("/model.ftgs.ply")
    for tag in (first.headers["etag"], first.headers["etag"][2:], '"wrong"'):
        assert client.get("/model.ftgs.ply", headers={"If-Match": tag}).status_code == 412
    assert client.get("/model.ftgs.ply", headers={"If-Match": "*"}).status_code == 200
    assert (
        client.get(
            "/model.ftgs.ply",
            headers={
                "If-Unmodified-Since": "Mon, 01 Jan 1990 00:00:00 GMT",
            },
        ).status_code
        == 412
    )
    assert (
        client.get(
            "/model.ftgs.ply",
            headers={
                "If-Match": "*",
                "If-Unmodified-Since": "Mon, 01 Jan 1990 00:00:00 GMT",
            },
        ).status_code
        == 200
    )


def test_304_does_not_read_file(client, monkeypatch):
    import anyio

    first = client.get("/model.ftgs.ply")

    async def forbidden_read(*args, **kwargs):
        raise AssertionError("a 304 must not read model contents")

    monkeypatch.setattr(anyio.AsyncFile, "read", forbidden_read)
    assert (
        client.get(
            "/model.ftgs.ply",
            headers={
                "If-None-Match": first.headers["etag"],
            },
        ).status_code
        == 304
    )


def test_repeated_condition_fields_and_no_store(client):
    tag = client.get("/model.ftgs.ply").headers["etag"]
    assert (
        client.get(
            "/model.ftgs.ply",
            headers=[
                ("If-None-Match", '"other"'),
                ("If-None-Match", tag),
            ],
        ).status_code
        == 304
    )
    result = client.get(
        "/model.ftgs.ply",
        headers=[
            ("Cache-Control", "max-age=0"),
            ("Cache-Control", "no-store"),
            ("If-None-Match", tag),
        ],
    )
    assert result.status_code == 200
    assert "no-store" in result.headers["cache-control"]
    assert client.head("/?archive=tar").status_code == 405


@pytest.mark.parametrize(
    "date",
    [
        "Sun, 06 Nov 1994 08:49:37 GMT",
        "Sunday, 06-Nov-94 08:49:37 GMT",
        "Sun Nov  6 08:49:37 1994",
    ],
)
def test_legacy_http_dates(date):
    timestamp = 784111777
    st = SimpleNamespace(
        st_dev=1, st_ino=2, st_size=32, st_mtime_ns=timestamp * 10**9, st_ctime_ns=timestamp * 10**9
    )
    assert (
        prepare_file_revalidation(st, Headers({"If-Modified-Since": date}), MutableHeaders())[0]
        == 304
    )
    assert (
        prepare_file_revalidation(
            st, Headers({"If-Modified-Since": date + " garbage"}), MutableHeaders()
        )[0]
        is None
    )


def test_date_validation_and_stricter_policy(model):
    old = int(time.time()) - 3600
    # Pure metadata fixture: real ctime cannot be backdated with utime.
    st = SimpleNamespace(
        st_dev=1, st_ino=2, st_size=32, st_mtime_ns=old * 10**9, st_ctime_ns=old * 10**9
    )
    headers = MutableHeaders()
    prepare_file_revalidation(st, Headers(), headers)
    date = headers["last-modified"]
    assert prepare_file_revalidation(st, Headers({"If-Modified-Since": date}), headers)[0] == 304
    assert prepare_file_revalidation(st, Headers({"If-Range": date}), headers) == (None, True)
    assert (
        prepare_file_revalidation(st, Headers({"If-Modified-Since": "broken"}), headers)[0] is None
    )
    headers["cache-control"] = "no-store, no-transform"
    headers["vary"] = "Accept-Encoding"
    status, _ = prepare_file_revalidation(st, Headers({"If-None-Match": "*"}), headers)
    assert status is None
    assert "no-store" in headers["cache-control"]
    assert "no-transform" in headers["cache-control"]
    assert "Accept-Encoding" in headers["vary"]


def test_date_must_not_hide_subsecond_changes():
    old = int(time.time()) - 3600
    headers = MutableHeaders()
    st = SimpleNamespace(
        st_dev=1, st_ino=2, st_size=32, st_mtime_ns=old * 10**9 + 1, st_ctime_ns=old * 10**9 + 1
    )
    prepare_file_revalidation(st, Headers(), headers)
    date = headers["last-modified"]
    st.st_ctime_ns += 1
    assert prepare_file_revalidation(st, Headers({"If-Modified-Since": date}), headers)[0] is None
    assert prepare_file_revalidation(st, Headers({"If-Range": date}), headers) == (None, False)
    assert prepare_file_revalidation(st, Headers({"If-Unmodified-Since": date}), headers)[0] == 412


def test_no_store_probe_and_missing_paths(client, model):
    result = client.get(
        "/model.ftgs.ply",
        headers={
            "Cache-Control": "no-store",
            "Range": "bytes=0-0",
            "If-None-Match": "*",
        },
    )
    assert result.status_code == 206
    assert len(result.content) == 1
    assert "no-store" in result.headers["cache-control"]
    assert client.get("/missing", headers={"If-None-Match": "*"}).status_code == 404
    outside = model.parent.parent / (model.parent.name + "-outside")
    outside.write_bytes(b"secret")
    (model.parent / "escape").symlink_to(outside)
    # Existing pack-output symlinks are deliberately allowed by the service.
    assert client.get("/escape", headers={"If-None-Match": "*"}).status_code == 304
    assert client.get("/%2e%2e/outside", headers={"If-None-Match": "*"}).status_code == 403


@contextmanager
def serve_tcp(app):
    """An actual Uvicorn instance bound only to an ephemeral loopback port."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("isolated server failed to start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


def admission(app, revoked):
    @app.middleware("http")
    async def authorize(request, call_next):
        account = request.cookies.get("account") or request.headers.get(
            "authorization", ""
        ).removeprefix("Bearer ")
        if account not in ("alice", "bob"):
            return Response(status_code=401, headers={"Cache-Control": "no-store"})
        if account in revoked or (account == "bob" and "private" in request.url.path):
            return Response(status_code=403, headers={"Cache-Control": "no-store"})
        return await call_next(request)


@pytest.mark.parametrize("credential", ["cookie", "bearer"])
def test_real_gateway_file_service_accounts_and_protocol(tmp_path, monkeypatch, credential):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    (tmp_path / "private.ply").write_bytes(b"alice's model")
    (tmp_path / "shared.splatv").write_bytes(b"shared model")
    files = create_fileserver_app(workspace_root=tmp_path)
    received = []

    @files.middleware("http")
    async def record(request, call_next):
        received.append(dict(request.headers))
        return await call_next(request)

    gateway = FastAPI()
    gateway.add_middleware(GZipMiddleware, minimum_size=1)
    revoked = set()
    admission(gateway, revoked)
    # This client is owned by this isolated gateway loop, not the production singleton.
    monkeypatch.setattr(proxy, "_shared_client", None)

    @gateway.on_event("shutdown")
    async def close_client():
        await proxy._reset_shared_client()

    with serve_tcp(files) as origin:
        session = SimpleNamespace(
            advertised_url=origin,
            file_server_host=None,
            file_server_port=None,
            workspace_root=str(tmp_path),
            legacy_workspace_roots=[],
        )
        registry = SimpleNamespace(get_session=lambda _: session)

        @gateway.api_route("/proxy/{node_id}/{path:path}", methods=["GET", "HEAD"])
        async def forward(node_id: str, path: str, request: Request):
            return await proxy.proxy_get(node_id, path, request, registry)

        with serve_tcp(gateway) as base, httpx.Client(base_url=base) as browser:

            def auth(account):
                return (
                    {"Cookie": f"account={account}"}
                    if credential == "cookie"
                    else {"Authorization": f"Bearer {account}"}
                )

            url = "/proxy/node/private.ply"
            first = browser.get(url, headers=auth("alice"))
            assert first.status_code == 200
            assert_private(first)
            conditional = {"If-None-Match": first.headers["etag"]}
            unchanged = browser.get(url, headers={**auth("alice"), **conditional})
            assert unchanged.status_code == 304 and unchanged.content == b""
            assert_private(unchanged)

            # Starlette may append Accept-Encoding again on compression;
            # repeated Vary tokens have the same cache selection semantics.
            def vary_fields(response):
                return {field.strip().lower() for field in response.headers["vary"].split(",")}

            assert vary_fields(unchanged) == vary_fields(first)
            assert "Accept-Encoding" in unchanged.headers["vary"]
            admitted_count = len(received)
            for account, expected in (("bob", 403), ("unknown", 401)):
                assert (
                    browser.get(url, headers={**auth(account), **conditional}).status_code
                    == expected
                )
            revoked.add("alice")
            assert browser.get(url, headers={**auth("alice"), **conditional}).status_code == 403
            revoked.clear()
            assert browser.get(url, headers=conditional).status_code == 401
            assert len(received) == admitted_count
            head = browser.head(url, headers=auth("alice"))
            assert head.status_code == 200 and head.content == b""
            ranged = browser.get(url, headers={**auth("alice"), "Range": "bytes=0-0"})
            assert ranged.status_code == 206 and ranged.content == b"a"
            full = browser.get(
                url,
                headers={**auth("alice"), "Range": "bytes=0-0", "If-Range": first.headers["etag"]},
            )
            assert full.status_code == 200 and full.content == first.content
            for account in ("alice", "bob"):
                assert (
                    browser.get("/proxy/node/shared.splatv", headers=auth(account)).status_code
                    == 200
                )
            assert all("cookie" not in h and "authorization" not in h for h in received)
            assert any("if-range" in h for h in received)
            path = tmp_path / "private.ply"
            st = path.stat()
            path.write_bytes(b"z" * st.st_size)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            changed = browser.get(url, headers={**auth("alice"), **conditional})
            assert changed.status_code == 200 and changed.content == b"z" * st.st_size
            assert changed.headers["etag"] != first.headers["etag"]


@pytest.mark.parametrize("method,status", [("GET", 304), ("HEAD", 200), ("GET", 206)])
async def test_node_tunnel_preserves_conditions_and_vary(method, status):
    """Exercise the actual node tunnel serializer with a controlled transport."""
    from hololab.node.file_tunnel import FileTunnelClient

    seen = []

    async def upstream(request):
        seen.append(dict(request.headers))

        async def chunks():
            if status == 206:
                yield b"x"

        return httpx.Response(
            status,
            headers={
                "vary": "Cookie, Authorization",
                "cache-control": "private, no-cache",
                "etag": 'W/"revision"',
            },
            content=chunks(),
        )

    class Socket:
        def __init__(self):
            self.sent = []

        async def send(self, message):
            self.sent.append(message)

        async def recv(self):
            await asyncio.Event().wait()

    socket = Socket()
    node = FileTunnelClient(gateway_url="ws://isolated", file_server_port=1)
    conditions = {
        "range": "bytes=0-0",
        "if-range": '"revision"',
        "if-none-match": 'W/"revision"',
        "if-modified-since": "date",
        "if-match": "*",
        "if-unmodified-since": "date",
        "cache-control": "no-store",
        "pragma": "no-cache",
        "authorization": "must not forward",
        "cookie": "must not forward",
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        node._client = client
        await node._serve(
            socket,
            {"stream_id": "test", "method": method, "path": "/model.ply", "headers": conditions},
        )
    for name, value in conditions.items():
        if name not in ("authorization", "cookie"):
            assert seen[0][name] == value
    assert "authorization" not in seen[0] and "cookie" not in seen[0]
    header = json.loads(socket.sent[0])
    assert header["status"] == status
    assert header["headers"]["vary"] == "Cookie, Authorization"
    assert json.loads(socket.sent[-1])["kind"] == "end"
