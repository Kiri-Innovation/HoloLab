"""Launch the real Cases browser acceptance test in an isolated HoloLab home.

Build the frontend first, then run this script with the HoloLab Python
environment. Set HOLOLAB_CASES_TEST_PREFIX to a local conda environment.
HOLOLAB_CASES_TEST_CONDA and HOLOLAB_CASES_TEST_CHROME select executables.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]


def fixture_pack(directory: Path, name: str, *, source: bool, reuse: bool = True) -> None:
    directory = directory / f"{name}@0.0.1"
    directory.mkdir(parents=True)
    port = {"tags": ["text"], "storage": "file"}
    params = (
        {
            "filename": {"type": "path", "must_exist": True, "path_kind": "file"},
            "passes": {"type": "int", "default": 1},
        }
        if source
        else {"suffix": {"type": "string", "default": ""}}
    )
    args = (
        ["read", "{{ params.filename }}", "{{ params.passes }}"]
        if source
        else ["check", "{{ inputs.data }}", "{{ params.suffix }}"]
    )
    manifest = {
        "apiVersion": "hololab.dev/v1",
        "kind": "Algorithm",
        "name": f"community/{name}",
        "version": "0.0.1",
        "description": "Local Cases test fixture",
        "category": "test",
        "inputs": {} if source else {"data": port},
        "params": params,
        "outputs": {"result": {**port, "preview": {"viewer": "text"}}},
        "runtime": {"env": "cases-fixture"},
        **({"requires": {"python": ">=3.10"}, "case_reuse": True} if reuse else {}),
        "exec": {
            "shell": 'python "{{ pack_dir }}/run.py" '
            + " ".join(f'"{arg}"' for arg in [*args, "{{ outputs.result }}"])
        },
    }
    (directory / "manifest.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    script = """from pathlib import Path
import sys
import time

mode, source, value, output = sys.argv[1:]
content = Path(source).read_text()
if mode == "read":
    time.sleep(2)
    if content == "fixture upstream failure":
        raise ValueError(content)
    content += ":" + value
elif value == "fail":
    raise ValueError("fixture consumer failure")
elif value == "symlink":
    Path(output).symlink_to(source)
    raise SystemExit(0)
else:
    content += value
Path(output).write_text(content)
"""
    (directory / "run.py").write_text(script, encoding="utf-8")


def image_fixture(directory: Path) -> None:
    pack = directory / "cases-live-image@0.0.1"
    pack.mkdir()
    (pack / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "hololab.dev/v1",
                "kind": "Algorithm",
                "name": "community/cases-live-image",
                "version": "0.0.1",
                "description": "Local Cases image preview fixture",
                "category": "test",
                "outputs": {
                    "result": {"tags": ["image"], "storage": "file", "preview": {"viewer": "image"}}
                },
                "runtime": {"env": "cases-fixture"},
                "exec": {"shell": 'cp "{{ pack_dir }}/sample.png" "{{ outputs.result }}"'},
            }
        ),
        encoding="utf-8",
    )
    from base64 import b64decode

    (pack / "sample.png").write_bytes(
        b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jfL0AAAAASUVORK5CYII="
        )
    )


def ports():
    # Reserve two distinct addresses until both have been allocated.
    with socket.socket() as gateway, socket.socket() as files:
        for listener in (gateway, files):
            listener.bind(("127.0.0.1", 0))
        return gateway.getsockname()[1], files.getsockname()[1]


def main() -> None:
    if not (ROOT / "hololab/frontend/dist/index.html").is_file():
        raise SystemExit("Build the HoloLab frontend first.")
    prefix = os.environ.get("HOLOLAB_CASES_TEST_PREFIX")
    if not prefix or not Path(prefix).is_absolute():
        raise SystemExit("Set HOLOLAB_CASES_TEST_PREFIX to an absolute conda prefix.")
    with tempfile.TemporaryDirectory(prefix="hololab-cases-live-") as tmp:
        location = Path(tmp)
        manual = "--manual" in sys.argv
        incremental = "--incremental" in sys.argv or manual
        fixture_pack(location / "packs", "cases-live-read", source=True, reuse=incremental)
        fixture_pack(location / "packs", "cases-live-check", source=False, reuse=incremental)
        fixture_pack(location / "packs", "cases-live-opaque", source=False, reuse=False)
        if incremental:
            image_fixture(location / "packs")
        gateway, files = ports()
        config = location / "home" / "node" / "config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text(
            yaml.safe_dump(
                {
                    "node_name": "hololab-cases-test",
                    "pack_dirs": [str(location / "packs")],
                    "file_server_port": files,
                    "workspace_root": str(location / "artifacts"),
                    "envs": {"cases-fixture": prefix},
                    "conda_bin": os.environ.get("HOLOLAB_CASES_TEST_CONDA", "conda"),
                }
            ),
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "HOLOLAB_HOME": str(location / "home"),
            "HOLOLAB_WORKFLOW_ROOT": str(location / "recipes"),
            "HOLOLAB_CASES_TEST_URL": f"http://127.0.0.1:{gateway}",
            "HOLOLAB_CASES_TEST_DATA": tmp,
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"])),
        }
        for key in ("HOLOLAB_DEV", "HOLOLAB_RECIPE_AUTHORITY"):
            env.pop(key, None)
        log_path = location / "service.log"
        with log_path.open("w") as log:
            service = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "from hololab.cli import app; app()",
                    "start",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(gateway),
                    "--node-config",
                    str(config),
                ],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                with httpx.Client(
                    base_url=env["HOLOLAB_CASES_TEST_URL"], trust_env=False
                ) as client:
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline and service.poll() is None:
                        try:
                            response = client.get("/api/pack-catalog")
                            response.raise_for_status()
                            if any(
                                row["name"] == "community/cases-live-check"
                                for row in response.json()
                            ):
                                break
                        except httpx.HTTPError:
                            pass
                        time.sleep(0.2)
                    else:
                        raise RuntimeError("Isolated compute node did not register")
                scenario = "cases-live.mjs"
                if manual:
                    scenario = "cases-manual-live.mjs"
                elif incremental:
                    scenario = "cases-inheritance-live.mjs"
                subprocess.run(
                    [
                        "node",
                        f"e2e/{scenario}",
                    ],
                    cwd=ROOT / "hololab/frontend",
                    env=env,
                    check=True,
                    timeout=240,
                )
            except Exception:
                useful = [
                    line
                    for line in log_path.read_text().splitlines()
                    if "change detected" not in line
                    and "/ws/file-tunnel?" not in line
                    and "connection open" not in line
                    and "connection closed" not in line
                ]
                print(
                    re.sub(r"(?i)token=[^&\s]+", "token=[redacted]", "\n".join(useful[-80:])),
                    file=sys.stderr,
                )
                raise
            finally:
                service.terminate()
                try:
                    service.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait()


if __name__ == "__main__":
    main()
