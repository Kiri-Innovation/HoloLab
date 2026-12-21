"""Metadata-only environment checks; never installs or imports algorithm packages."""

from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from hololab.node import resource_lens

BOUNDARY = "本地能力检查只覆盖已声明且在可探测范围内的项; 通过不代表一定能运行。环境未冻结、未被代码身份覆盖。"
# Hardware discovery invokes ``nvidia-smi`` and is markedly slower than the
# metadata fingerprint.  GPU topology cannot change during a normal process
# lifetime, while a visibility mask can, so cache it briefly per exact mask.
# A user-requested fresh check always bypasses this cache.
GPU_PROBE_CACHE_TTL_S = 30.0
PROBE = """import sys,json,os,importlib.metadata as m
items = list(m.distributions())
packages = {}
for d in items:
 if d.metadata["Name"]: packages.setdefault(d.metadata["Name"].lower().replace("_","-"),d.version)
print(json.dumps({"python":sys.version.split()[0],
 "packages":packages, "cuda_visible_devices":os.environ.get("CUDA_VISIBLE_DEVICES"),
 "paths":list(set(sys.path+[str(d.locate_file("")) for d in items]))}))
"""


def _stamp_path(path_str: str):
    try:
        s = os.stat(path_str)
        return path_str, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size
    except FileNotFoundError:
        return path_str, None


def stamp(path: Path):
    return _stamp_path(str(path))


def fingerprint(prefix: Path, paths: list[str]) -> str:
    """Stat installation metadata, not package code. Detect pip/conda/editable installs."""
    roots = {prefix / "conda-meta", *prefix.glob("lib/python*/site-packages")}
    roots.update(Path(p) for p in paths if p and Path(p).is_absolute())
    stamps = [stamp(prefix), stamp(prefix / "bin/python")]
    for root in sorted(roots):
        root_str = str(root)
        stamps.append(_stamp_path(root_str))
        try:
            with os.scandir(root_str) as it:
                entries = sorted(it, key=lambda entry: entry.name)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        is_conda_meta = root.name == "conda-meta"
        for entry in entries:
            name = entry.name
            if not (
                is_conda_meta or name.endswith((".dist-info", ".egg-info", ".egg-link", ".pth"))
            ):
                continue
            try:
                s = entry.stat(follow_symlinks=True)
                stamps.append((entry.path, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size))
                is_dir = (
                    os.path.isdir(entry.path)
                    if entry.is_symlink()
                    else entry.is_dir(follow_symlinks=False)
                )
            except FileNotFoundError:
                stamps.append((entry.path, None))
                is_dir = False
            if is_dir:
                stamps.extend(
                    _stamp_path(f"{entry.path}/{meta}")
                    for meta in ("METADATA", "PKG-INFO", "direct_url.json")
                )
    return hashlib.sha256(json.dumps(stamps).encode()).hexdigest()


def probe_environment(prefix: Path, conda_bin: str, activated: dict | None) -> dict:
    if not prefix.is_dir() or not (prefix / "bin/python").is_file():
        raise ValueError(f"环境目录或 Python 不存在: {prefix}")
    if activated is not None:
        command = [str(prefix / "bin/python"), "-c", PROBE]
        env = activated
    else:
        from hololab.node.env_cache import _daemon_env

        command = [
            conda_bin,
            "run",
            "-p",
            str(prefix),
            "--no-capture-output",
            "python",
            "-c",
            PROBE,
        ]
        env = _daemon_env()
    result = subprocess.run(
        command, env=env, cwd=prefix, capture_output=True, text=True, timeout=20, check=True
    )
    data = json.loads(result.stdout)
    data["packages"] = {canonicalize_name(k): v for k, v in data["packages"].items()}
    data["package_sources"] = dict.fromkeys(data["packages"], "python-distribution")
    for metadata in sorted((prefix / "conda-meta").glob("*.json")):
        item = json.loads(metadata.read_text())
        name = canonicalize_name(item["name"])
        if name not in data["packages"]:
            data["packages"][name] = item["version"]
            data["package_sources"][name] = "conda-meta"
    return data


_NVML_LOCK = threading.Lock()
_NVML_LIB: ctypes.CDLL | None = None
_NVML_FAILED = False


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


def _probe_gpus_nvml(visible: str | None) -> dict | None:
    """Query live GPU/driver metadata directly via NVML without spawning nvidia-smi."""
    global _NVML_LIB, _NVML_FAILED
    with _NVML_LOCK:
        if _NVML_FAILED:
            return None
        if _NVML_LIB is None:
            try:
                lib = ctypes.CDLL("libnvidia-ml.so.1")
                if lib.nvmlInit_v2() != 0:
                    _NVML_FAILED = True
                    return None
                _NVML_LIB = lib
            except OSError:
                _NVML_FAILED = True
                return None
        lib = _NVML_LIB
        try:
            count = ctypes.c_uint()
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0:
                return None
            driver_buf = ctypes.create_string_buffer(80)
            if lib.nvmlSystemGetDriverVersion(driver_buf, len(driver_buf)) != 0:
                return None
            driver = driver_buf.value.decode("utf-8", errors="replace").strip()
            cuda_ver = ctypes.c_int()
            cuda: str | None = None
            if lib.nvmlSystemGetCudaDriverVersion_v2(ctypes.byref(cuda_ver)) == 0:
                cuda = f"{cuda_ver.value // 1000}.{(cuda_ver.value % 1000) // 10}"
            visible_set = set(visible.split(",")) if visible is not None else None
            gpus = []
            for idx in range(count.value):
                handle = ctypes.c_void_p()
                if lib.nvmlDeviceGetHandleByIndex_v2(idx, ctypes.byref(handle)) != 0:
                    return None
                uuid_buf = ctypes.create_string_buffer(80)
                name_buf = ctypes.create_string_buffer(96)
                mem = _NvmlMemory()
                if (
                    lib.nvmlDeviceGetUUID(handle, uuid_buf, len(uuid_buf)) != 0
                    or lib.nvmlDeviceGetName(handle, name_buf, len(name_buf)) != 0
                    or lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem)) != 0
                ):
                    return None
                index_str = str(idx)
                uuid_str = uuid_buf.value.decode("utf-8", errors="replace").strip()
                if (
                    visible_set is not None
                    and index_str not in visible_set
                    and uuid_str not in visible_set
                ):
                    continue
                major, minor = ctypes.c_int(), ctypes.c_int()
                arch = None
                if (
                    lib.nvmlDeviceGetCudaComputeCapability(
                        handle, ctypes.byref(major), ctypes.byref(minor)
                    )
                    == 0
                ):
                    arch = f"sm{major.value}{minor.value}"
                gpus.append(
                    {
                        "index": index_str,
                        "uuid": uuid_str,
                        "name": name_buf.value.decode("utf-8", errors="replace").strip(),
                        "vram_gb": mem.total / (1024 * 1024 * 1024),
                        "driver": driver,
                        "arch": arch,
                    }
                )
            return {"gpus": gpus, "driver_cuda": cuda}
        except (AttributeError, OSError, ValueError):
            return None


def probe_gpus(visible: str | None) -> dict:
    nvml_result = _probe_gpus_nvml(visible)
    if nvml_result is not None:
        return nvml_result
    gpus = []
    for row in resource_lens.query("index,uuid,name,memory.total,driver_version", "gpu"):
        index, uuid, name, memory, driver = (v.strip() for v in row)
        if (
            visible is not None
            and index not in visible.split(",")
            and uuid not in visible.split(",")
        ):
            continue
        gpus.append(
            {
                "index": index,
                "uuid": uuid,
                "name": name,
                "vram_gb": float(memory) / 1024,
                "driver": driver,
                "arch": None,
            }
        )
    try:
        arches = {
            r[0].strip(): "sm" + r[1].strip().replace(".", "")
            for r in resource_lens.query("uuid,compute_cap", "gpu")
        }
        for gpu in gpus:
            gpu["arch"] = arches.get(gpu["uuid"])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass  # Unknown architecture only fails an explicit arch requirement.
    cuda = None
    try:
        result = subprocess.run(
            ["nvidia-smi", "-q", "-x"], capture_output=True, text=True, timeout=3, check=True
        )
        cuda = ET.fromstring(result.stdout).findtext("cuda_version")
    except (OSError, subprocess.SubprocessError, ET.ParseError):
        pass
    return {"gpus": gpus, "driver_cuda": cuda}


def enforce(report: dict) -> None:
    if report["status"] in ("missing", "unknown"):
        details = "; ".join(
            f"{item['item']}: 要求={item['required']}; 当前={item['actual']}; {item['remedy']}"
            for item in report["issues"]
        )
        raise ValueError("本地能力检查失败, 任务未启动。" + details)


class CapabilityChecker:
    def __init__(self):
        self._cache: dict = {}
        self._gpu_cache: dict[str | None, tuple[float, dict, str | None]] = {}
        self._lock = threading.Lock()
        self._environment_locks: dict[tuple[str, str, str], threading.Lock] = {}

    def check(
        self,
        manifest,
        envs: dict,
        conda_bin: str,
        activated: dict | None = None,
        *,
        fresh=False,
        check_batch_id: str | None = None,
    ) -> dict:
        contract = manifest.requires
        required = contract.as_dict() if contract is not None else None
        report = {
            "status": "undeclared" if contract is None else "satisfied",
            "checked_at": None,
            "issues": [],
            "boundary": BOUNDARY,
            "environment_covered": False,
            "runtime_verified": False,
            "env": manifest.runtime.env,
            "requires": required,
        }
        if contract is None:
            return report  # Historical packages must not acquire a new failure mode.
        if contract.is_empty():
            # ``requires: {}`` is an affirmative compatibility statement, not a
            # request to validate the runtime's default environment mapping.
            return report
        report["checked_at"] = time.time()

        def issue(item, required, actual, remedy, *, unknown=False):
            report["status"] = "unknown" if unknown else "missing"
            report["issues"].append(
                dict(item=item, required=required, actual=actual, remedy=remedy)
            )

        host_runtime = manifest.runtime.mode == "host"
        prefix_value = str(Path(sys.prefix)) if host_runtime else envs.get(manifest.runtime.env)
        if not prefix_value:
            issue(
                "env", manifest.runtime.env, "未映射", "在节点 config.yaml 的 envs 配置已有环境路径"
            )
            return report
        prefix = Path(prefix_value)
        report["prefix"] = str(prefix)
        activated = dict(os.environ) if host_runtime else activated
        visible = (activated or {}).get("CUDA_VISIBLE_DEVICES")
        try:
            key = (str(prefix), conda_bin, json.dumps(activated, sort_keys=True))
            with self._lock:
                environment_lock = self._environment_locks.setdefault(key, threading.Lock())
            # Different prefixes can be verified in parallel.  Equivalent
            # requests in one graph wait here and consume the first result.
            with environment_lock:
                with self._lock:
                    cached = self._cache.get(key)
                if cached and check_batch_id and cached[2] == check_batch_id:
                    data = copy.deepcopy(cached[1])
                    report["cache_hit"] = True
                else:
                    mark = fingerprint(prefix, cached[1]["paths"] if cached else [])
                    # A strict preparation has to validate the environment at
                    # *this* request, but that does not require launching a
                    # Python process and enumerating every distribution when
                    # the installation metadata is unchanged.  ``fingerprint``
                    # stats the interpreter, conda metadata, dist-info and
                    # editable-install markers used by the previous probe.
                    # Thus a fresh caller still observes an install/uninstall
                    # immediately, while an unchanged environment reuses the
                    # already checked inventory.
                    #
                    # Hardware remains below this block and is deliberately
                    # re-probed for ``fresh=True``; it is live state rather
                    # than installation metadata.
                    if cached and cached[0] == mark:
                        data = copy.deepcopy(cached[1])
                        report["cache_hit"] = True
                        if fresh:
                            report["fresh_fingerprint_validated"] = True
                    else:
                        data = probe_environment(prefix, conda_bin, activated)
                        after = fingerprint(prefix, data["paths"])
                        # Probe again if an install crossed the first read. Never cache a
                        # mixed inventory under a newer installation fingerprint.
                        if mark != after:
                            data = probe_environment(prefix, conda_bin, activated)
                            if fingerprint(prefix, data["paths"]) != after:
                                raise ValueError(
                                    "环境元数据在检查期间持续变化, 请安装结束后重新检查"
                                )
                        with self._lock:
                            if len(self._cache) >= 64:
                                self._cache.clear()
                            self._cache[key] = (after, copy.deepcopy(data), check_batch_id)
                        report["cache_hit"] = False
                with self._lock:
                    report["environment_fingerprint"] = self._cache[key][0]
            report["python"] = data["python"]
            visible = data.get("cuda_visible_devices", visible)
            if contract.python:
                spec = contract.python
                spec = spec if spec.startswith(("=", "<", ">", "!", "~")) else "==" + spec
                if Version(data["python"]) not in SpecifierSet(spec):
                    issue(
                        "python",
                        contract.python,
                        data["python"],
                        "选择满足版本要求的已有 Python 环境",
                    )
            report["packages"] = {}
            report["package_sources"] = {}
            for text in contract.packages:
                req = Requirement(text)
                installed = data["packages"].get(canonicalize_name(req.name))
                source = data.get("package_sources", {}).get(canonicalize_name(req.name))
                system_binary = False
                if installed is None and shutil.which(req.name):
                    # Packages in any runtime may require an OS binary such as
                    # ffmpeg rather than a Python distribution.  A versioned
                    # requirement still needs package metadata; an unpinned
                    # binary only needs to be executable on PATH.
                    installed = "system"
                    source = "system-path"
                    system_binary = True
                report["packages"][req.name] = installed
                report["package_sources"][req.name] = source
                try:
                    matches = (system_binary and not req.specifier) or (
                        installed is not None
                        and (not req.specifier or Version(installed) in req.specifier)
                    )
                except InvalidVersion:
                    matches = False
                if not matches:
                    issue(
                        "package:" + req.name,
                        text,
                        installed or "未安装",
                        "在所选环境手动安装/调整该发行包, 再重新检查",
                    )
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            issue(
                "env",
                str(prefix),
                str(exc),
                "检查环境路径、Python 和 conda 配置后重试",
                unknown=True,
            )
        if contract.gpu is not None or contract.cuda:
            try:
                with self._lock:
                    gpu_cached = self._gpu_cache.get(visible)
                    now = time.monotonic()
                    if gpu_cached is not None and (
                        (check_batch_id and gpu_cached[2] == check_batch_id)
                        or (not fresh and now - gpu_cached[0] < GPU_PROBE_CACHE_TTL_S)
                    ):
                        hardware = copy.deepcopy(gpu_cached[1])
                        report["hardware_cache_hit"] = True
                    else:
                        # Keep discovery inside the lock: a workflow can issue
                        # many capability requests at once, and they should
                        # share one expensive nvidia-smi invocation.
                        hardware = probe_gpus(visible)
                        if len(self._gpu_cache) >= 16:
                            self._gpu_cache.clear()
                        self._gpu_cache[visible] = (
                            time.monotonic(),
                            copy.deepcopy(hardware),
                            check_batch_id,
                        )
                        report["hardware_cache_hit"] = False
                report["hardware"] = hardware
                if contract.gpu is not None:
                    gpu_req = contract.gpu
                    matches = [
                        g
                        for g in hardware["gpus"]
                        if (gpu_req.vram_gb is None or g["vram_gb"] >= gpu_req.vram_gb)
                        and (not gpu_req.arch or g["arch"] in gpu_req.arch)
                    ]
                    if not matches:
                        issue(
                            "gpu",
                            gpu_req.model_dump(),
                            hardware["gpus"],
                            "选择有满足显存和架构要求的可见 GPU 的节点",
                        )
                if contract.cuda and (
                    not hardware["driver_cuda"]
                    or Version(hardware["driver_cuda"]) < Version(contract.cuda)
                ):
                    issue(
                        "cuda_driver",
                        contract.cuda,
                        hardware["driver_cuda"] or "无法探测",
                        "选择支持所需 CUDA 版本的驱动/节点; 此项不检查 toolkit",
                    )
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                issue(
                    "gpu",
                    "可探测 GPU/驱动",
                    str(exc),
                    "检查 NVIDIA 驱动及 nvidia-smi 可用性",
                    unknown=True,
                )
        return report
