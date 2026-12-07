"""Path-discovered type definitions. No data validation policy lives here."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import types
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any

from hololab.pack_discovery import discover, ignored
from hololab.paths import gateway_sqlite_path
from hololab.persistent_cache import PersistentCache

BUNDLED_ROOT = Path(__file__).resolve().parent
_module_lock = threading.RLock()


@lru_cache(maxsize=128)
def _load_function(path: str, source: bytes, function: str):
    name = "_hololab_type_" + hashlib.sha256(path.encode() + source).hexdigest()
    module = types.ModuleType(name)
    module.__file__ = path
    with _module_lock:
        sys.modules[name] = module
        try:
            exec(compile(source, path, "exec"), module.__dict__)
            return module.__dict__[function]
        finally:
            sys.modules.pop(name, None)


@dataclass(frozen=True)
class TypeDefinition:
    name: str
    directory: Path
    declaration: dict[str, Any]

    def call(self, hook: str, *args, **kwargs):
        target = self.declaration.get(hook)
        if not target:
            return None
        module, function = target.split(":", 1)
        path = self.directory / module
        if not path.resolve().is_relative_to(self.directory.resolve()):
            raise ValueError(f"type hook escapes its definition directory: {module}")
        return _load_function(str(path), path.read_bytes(), function)(*args, **kwargs)

    def summary(self, path: Path, storage: str) -> dict | None:
        if not self.declaration.get("summary"):
            return None
        try:
            result = subprocess.run(
                [sys.executable, "-m", "hololab.type_worker"],
                input=json.dumps(
                    {
                        "directory": str(self.directory),
                        "declaration": self.declaration,
                        "path": str(path),
                        "storage": storage,
                    }
                ),
                capture_output=True,
                text=True,
                timeout=2,
            )
            value = json.loads(result.stdout) if result.returncode == 0 else None
            return value if isinstance(value, dict) else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None


def _loadable(entry):
    """Check the definition envelope, never the artifact it describes."""
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        return False
    for hook in ("summary", "check_declaration", "validate_leaf", "check_header"):
        target = entry.get(hook)
        if target is not None and (not isinstance(target, str) or ":" not in target):
            return False
    for field in (
        "preview",
        "preview_rule",
        "preview_fallback",
        "dispatch",
        "content_dims",
        "summary_count",
    ):
        value = entry.get(field)
        if value is not None and not isinstance(value, dict):
            return False
    for field in ("dispatch", "preview_rule"):
        rule = entry.get(field, {})
        if rule is None or not isinstance(rule.get("order", 0), (int, float)):
            return False
    return True


def _resource_files(directory: Path) -> Iterator[Path]:
    """Visit type resources separately from manifest discovery."""
    from hololab.pack_install import RECEIPT

    for path in sorted(directory.iterdir()):
        if ignored(path.name) or path.is_symlink():
            continue
        if path.is_file():
            yield path
        elif path.is_dir() and not any(
            (path / marker).exists() for marker in ("manifest.yaml", RECEIPT, ".git")
        ):
            yield from _resource_files(path)


class TypeRegistry:
    def __init__(self, roots=(), *, bundled=True, persistent_cache=None):
        self._batch = ContextVar(f"type_registry_batch_{id(self)}", default=None)
        self.roots = tuple(Path(p) for p in roots)
        self.bundled = bundled
        self._catalog: tuple[dict[str, TypeDefinition], str] = ({}, "")
        self._lock = threading.RLock()
        self._persistent_cache = persistent_cache
        self.reload()

    @property
    def definitions(self):
        return (self._batch.get() or self._catalog)[0]

    @property
    def generation(self):
        return (self._batch.get() or self._catalog)[1]

    def bind_persistent_cache(self, path: Path) -> None:
        """Attach the gateway SQLite after its migrations have completed."""
        self._persistent_cache = PersistentCache(path)
        self.reload()

    def reload(self, roots=None):
        """Refresh the catalogue at startup or on the existing pack reload event."""
        with self._lock:
            if roots is not None:
                self.roots = tuple(Path(p) for p in roots)
            scan_roots = (*self.roots, *((BUNDLED_ROOT / "types",) if self.bundled else ()))
            definitions = {}
            digest = hashlib.sha256()
            resource_dirs = set()
            for root in scan_roots:
                for candidate in discover(root):
                    if candidate.kind == "Algorithm":
                        continue
                    data = candidate.data
                    entries = data.get("types") if candidate.kind == "TypeSet" else [data]
                    if not isinstance(entries, list):
                        continue
                    directory = candidate.path.parent
                    for entry in entries:
                        if _loadable(entry) and entry["name"] not in definitions:
                            definitions[entry["name"]] = TypeDefinition(
                                entry["name"], directory, entry
                            )
                            resource_dirs.add(directory)

            for name, definition in definitions.items():
                digest.update(repr((name, definition.directory, definition.declaration)).encode())
            for directory in sorted(resource_dirs):
                try:
                    for file in _resource_files(directory):
                        try:
                            digest.update(str(file).encode())
                            digest.update(hashlib.sha256(file.read_bytes()).digest())
                        except OSError:
                            continue
                except OSError:
                    continue

            generation = digest.hexdigest()
            if self._persistent_cache:
                key = json.dumps([str(p.absolute()) for p in scan_roots], separators=(",", ":"))
                if self._persistent_cache.get("type_registry", key, generation) is None:
                    self._persistent_cache.put(
                        "type_registry",
                        key,
                        generation,
                        [
                            {
                                "name": d.name,
                                "directory": str(d.directory),
                                "declaration": d.declaration,
                            }
                            for d in definitions.values()
                        ],
                    )
            self._catalog = definitions, generation
            return generation

    def refresh(self):
        """Return the current generation without accessing source directories."""
        return self.generation

    @contextmanager
    def read_batch(self):
        """Pin the current catalogue for one synchronous operation."""
        if self._batch.get() is not None:
            yield
            return
        token = self._batch.set(self._catalog)
        try:
            yield
        finally:
            self._batch.reset(token)

    def get(self, name):
        return self.definitions.get(name)


# This gives a restarted gateway its catalogue before FastAPI startup hooks
# run. The table DDL is idempotent; the formal gateway migration records it.
registry = TypeRegistry(persistent_cache=PersistentCache(gateway_sqlite_path()))


def type_read_batch(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with registry.read_batch():
            return function(*args, **kwargs)

    return wrapped


def configure(roots):
    registry.reload(roots)
