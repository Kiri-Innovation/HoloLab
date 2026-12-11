"""Resolve Type Pack codecs exclusively in the typed worker process."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import json
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.machinery import PathFinder
from pathlib import Path

import yaml

from hololab.pack_registry import TypeRelease, safe_relative
from hololab.source_loader import SourceOnlyLoader
from hololab.type_pack import (
    TYPE_LOCK,
    ArrayOutputBinding,
    TypeManifest,
    check_type_version,
    codec_file,
)
from hololab.typed_values import HType

RECEIPT = ".hololab-install.json"


@dataclass(frozen=True)
class CodecBinding:
    cls: type[HType]
    declaration: TypeManifest
    identity: dict[str, str]


class LockedCodecFinder:
    def __init__(self, files):
        self.files = files

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.files:
            file = self.files[fullname]
            return importlib.util.spec_from_file_location(
                fullname, file, loader=SourceOnlyLoader(fullname, str(file))
            )
        return None


def locked_type_files(manifest: Path, ports):
    files, declarations, _ = _locked_type_files(manifest, ports)
    return files, declarations


def locked_array_outputs(manifest: Path, declaration):
    """Describe the installed scalar outputs that support logical array access.

    Inventory reads only manifests and checksums. Runtime checks the Python
    implementation in the interpreter that executes the operation.
    """
    refs = declaration.type_locks
    outputs = {
        port: ref
        for port, ref in refs.items()
        if port in declaration.outputs and not declaration.outputs[port].arrayed
    }
    if not outputs:
        return {}
    _, _, metadata = _locked_type_files(manifest, refs)
    identities = {ref: identity for ref, (_, identity) in metadata.items()}
    return {
        port: ArrayOutputBinding(
            type_ref=ref, type_identities=identities, access=metadata[ref][0].array_access
        ).model_dump(mode="json")
        for port, ref in outputs.items()
        if metadata[ref][0].array_access is not None
    }


def _locked_type_files(manifest: Path, ports):
    installation = next(
        (parent for parent in manifest.parents if (parent / RECEIPT).is_file()), None
    )
    if installation is None or not (installation / TYPE_LOCK).is_file():
        raise ValueError(f"missing Type Pack lock for {manifest}; install the algorithm")
    lock = json.loads((installation / TYPE_LOCK).read_text())
    if lock.get("format") != 1 or lock.get("ports") != ports:
        raise ValueError(f"Type Pack lock does not match declared ports: {manifest}")
    files, declarations, metadata, versions = {}, {}, {}, {}
    releases = lock.get("releases", {})
    checksums = lock.get("files", {})
    pending = sorted(set(ports.values()), reverse=True)
    while pending:
        ref = pending.pop()
        check_type_version(versions, ref)
        if ref in declarations:
            continue
        if ref not in releases:
            raise ValueError(f"Type Pack lock is missing {ref}")
        release = TypeRelease.model_validate(releases[ref])
        if f"{release.typename}@{release.version}" != ref:
            raise ValueError(f"Type Pack lock has conflicting release identity: {ref}")
        root = installation / ".types" / ref / "content"
        path = root / safe_relative(release.manifest)
        if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"missing or invalid locked Type Pack {ref}: {path}")
        manifest_bytes = path.read_bytes()
        if hashlib.sha256(manifest_bytes).hexdigest() != checksums.get(ref, {}).get(
            "manifest_sha256"
        ):
            raise ValueError(f"locked Type manifest SHA-256 mismatch: {ref}")
        declaration = TypeManifest.model_validate(yaml.safe_load(manifest_bytes))
        if (declaration.name, declaration.version) != (release.typename, release.version):
            raise ValueError(f"installed Type Pack identity conflicts with lock: {ref}")
        module, name = declaration.codec.split(":")
        if module in files:
            raise ValueError(f"conflicting Type codec module {module}: {ref}")
        file = codec_file(path.parent, declaration.codec).resolve()
        if not file.is_relative_to(installation.resolve()):
            raise ValueError(f"Type codec escapes installation: {ref}")
        if hashlib.sha256(file.read_bytes()).hexdigest() != checksums[ref].get("codec_sha256"):
            raise ValueError(f"locked Type codec SHA-256 mismatch: {ref}")
        files[module] = file
        declarations[ref] = module, name
        metadata[ref] = (
            declaration,
            {
                "code_sha256": release.code_sha256,
                "manifest_sha256": checksums[ref]["manifest_sha256"],
                "codec_sha256": checksums[ref]["codec_sha256"],
            },
        )
        pending.extend(reversed(declaration.dependencies))
    if releases.keys() != declarations.keys() or checksums.keys() != declarations.keys():
        raise ValueError(f"Type Pack lock contains undeclared releases: {manifest}")
    return files, declarations, metadata


@contextmanager
def locked_codecs(manifest: Path, ports):
    with locked_codec_bindings(manifest, ports) as bindings:
        yield {port: bindings[ref].cls for port, ref in ports.items()}


@contextmanager
def locked_codec_bindings(manifest: Path, ports, *, expected_identities=None, load_refs=None):
    if not ports:
        yield {}
        return
    files, declarations, metadata = _locked_type_files(manifest, ports)
    if (
        expected_identities is not None
        and {ref: identity for ref, (_, identity) in metadata.items()} != expected_identities
    ):
        raise ValueError("array operation Type Pack lock differs from the execution plan")
    if load_refs is not None:
        required = set()
        pending = list(load_refs)
        while pending:
            ref = pending.pop()
            if ref in required:
                continue
            required.add(ref)
            pending.extend(metadata[ref][0].dependencies)
        declarations = {ref: entry for ref, entry in declarations.items() if ref in required}
        files = {module: files[module] for module, _ in declarations.values()}
    for module in files:
        if module in sys.modules or PathFinder.find_spec(module, [str(manifest.parent), *sys.path]):
            raise ValueError(
                f"locked Type codec module conflicts with algorithm environment: {module}"
            )
    finder = LockedCodecFinder(files)
    sys.meta_path.insert(0, finder)
    try:
        codecs = {}
        for ref, (module, name) in declarations.items():
            try:
                cls = getattr(importlib.import_module(module), name)
            except (ImportError, AttributeError) as exc:
                raise ValueError(f"cannot load locked Type codec {ref}: {exc}") from exc
            if not inspect.isclass(cls) or not issubclass(cls, HType):
                raise ValueError(f"locked Type codec must be an HType class: {ref}")
            codecs[ref] = CodecBinding(cls, *metadata[ref])
        _validate_array_access(codecs)
        yield codecs
    finally:
        sys.meta_path.remove(finder)
        for module in files:
            sys.modules.pop(module, None)


def _validate_array_access(codecs):
    from hololab.array_values import ArrayValue, SliceableArrayValue

    for ref, binding in codecs.items():
        cls = binding.cls
        access = binding.declaration.array_access
        if not access:
            if issubclass(cls, ArrayValue):
                raise ValueError(f"array codec lacks array_access declaration: {ref}")
            continue
        element = codecs[access.element].cls
        if not issubclass(cls, ArrayValue) or cls.element_type() is not element:
            raise ValueError(f"codec element class disagrees with array_access: {ref}")
        if issubclass(cls, SliceableArrayValue) != access.sliceable:
            raise ValueError(f"codec slice support disagrees with array_access: {ref}")
