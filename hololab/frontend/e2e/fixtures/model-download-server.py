import argparse
import hashlib
import http.server
import json
import pathlib
import time
import urllib.parse
import urllib.request

parser = argparse.ArgumentParser(
    description="Loopback-only streamed model/cache browser fixtures; never writes artifacts."
)
parser.add_argument("--build", type=pathlib.Path, required=True)
parser.add_argument("--fixtures", type=pathlib.Path, required=True)
parser.add_argument("--port", type=int, default=8858)
args = parser.parse_args()
root = args.build.resolve()
fixtures = args.fixtures.resolve()
generation = 1
logs = []


class H(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def end_headers(self):
        self.send_header("Connection", "close")
        self.close_connection = True
        super().end_headers()

    def log_message(self, *args):
        pass

    def translate_path(self, p):
        sub = (
            urllib.parse.unquote(urllib.parse.urlsplit(p).path)
            .removeprefix("/colmaputil/")
            .lstrip("/")
        )
        target = (root / sub).resolve()
        return str(target if target.is_relative_to(root) else root / "not-a-fixture")

    def do_POST(self):
        global generation
        if self.path != "/fixture-generation":
            self.send_error(404)
            return
        generation = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["generation"]
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/fixture-log":
            data = json.dumps(logs).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path.startswith("/fixtures/"):
            kind = (
                "ftgs.ply"
                if u.path.endswith(".ftgs.ply")
                else "splatv"
                if u.path.endswith(".splatv")
                else "ply"
            )
            variant = (
                "b"
                if "handle-b" in u.path
                or ("mutable" in u.path and generation == 2)
                or ("account" in u.path and "fixture-account=b" in self.headers.get("Cookie", ""))
                else "a"
            )
            path = fixtures / (variant + "." + kind)
            data = path.read_bytes()
            mode = q.get("mode", ["slow"])[0]
            ranged = self.headers.get("Range") is not None
            etag = '"' + hashlib.sha256(data).hexdigest() + '"'
            entry = {
                "url": self.path,
                "range": ranged,
                "account": variant,
                "conditional": self.headers.get("If-None-Match"),
                "sent": 0,
            }
            logs.append(entry)
            if mode == "error":
                self.send_response(503)
                self.end_headers()
                entry["status"] = 503
                return
            if not ranged and self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                entry["status"] = 304
                return
            self.send_response(206 if ranged else 200)
            entry["status"] = 206 if ranged else 200
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store" if ranged else "private, max-age=3600")
            self.send_header("Vary", "Cookie")
            self.send_header("Content-Type", "application/octet-stream")
            if ranged:
                self.send_header("Content-Range", f"bytes 0-0/{len(data)}")
                data = data[:1]
            if mode != "unknown" or ranged:
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if mode == "cut" and not ranged:
                data = data[: len(data) // 3]
            chunk = 1021 if kind == "ply" else 4093
            try:
                for start in range(0, len(data), chunk):
                    part = data[start : start + chunk]
                    self.wfile.write(part)
                    self.wfile.flush()
                    entry["sent"] += len(part)
                    if not ranged and mode not in ["cache", "account"]:
                        time.sleep(0.06 if kind == "ply" else 0.012)
            except (BrokenPipeError, ConnectionResetError):
                entry["cancelled"] = True
            return
        if u.path.startswith(("/api/", "/proxy/")):
            req = urllib.request.Request(
                "http://127.0.0.1:8828" + self.path,
                headers={
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() in ["range", "if-none-match", "if-modified-since"]
                },
            )
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as r:
                    self.send_response(r.status)
                    for k, v in r.headers.items():
                        if k.lower() not in ["transfer-encoding", "connection"]:
                            self.send_header(k, v)
                    self.end_headers()
                    while part := r.read(65536):
                        self.wfile.write(part)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        super().do_GET()


http.server.ThreadingHTTPServer(("127.0.0.1", args.port), H).serve_forever()
