"""Read a logical array through a verified Type Pack and write one operation result."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__" and not __package__:
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from hololab.array_values import array_item, array_length, array_slice
from hololab.locked_codecs import locked_codec_bindings
from hololab.manifest.schema import OutputSpec, load_manifest
from hololab.typed_values import RunContext
from hololab.typed_worker import bind_value


def _verify_owned_directory(directory: Path) -> None:
    # An output is transferred and collected independently of the input.
    # Following an arbitrary codec-created link would expose paths outside it
    # or leave a handle depending on transient scratch state.
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                _verify_owned_directory(Path(entry.path))
            elif not entry.is_file(follow_symlinks=False):
                raise ValueError(f"array codec wrote a link or special file: {entry.name}")


def run(manifest_path: Path, request: dict) -> None:
    """Execute inside a node-selected interpreter using its local installation.

    The caller selects the installation and pins its dependency identities.
    Artifact bytes supply only input data, never an import path or code identity.
    """
    manifest_path = manifest_path.resolve()
    manifest, _ = load_manifest(manifest_path)
    typed = manifest.exec.typed
    port = request["port"]
    spec = manifest.outputs.get(port)
    ref = typed.type_packs.get(port) if typed else None
    if spec is None or spec.arrayed or ref != request["type_ref"] or ref is None:
        raise ValueError("array operation requires a locked scalar output port")

    source = Path(request["input"]).resolve(strict=True)
    if (spec.storage.value == "dir" and not source.is_dir()) or (
        spec.storage.value == "file" and not source.is_file()
    ):
        raise ValueError("array operation input storage differs from the source port")
    output = Path(request["output"]).absolute()
    ctx = RunContext(Path(request["scratch"]).resolve())
    protected = (source, manifest_path.parent, (manifest_path.parent / manifest.root).resolve())
    for path in (ctx.scratch, output.resolve()):
        if any(path.is_relative_to(p) or p.is_relative_to(path) for p in protected):
            raise ValueError(f"overlapping array operation paths: {path}")
        protected += (path,)
    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise ValueError(f"array operation output already exists: {output}")
    ctx.scratch.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    expected_identities = request["type_identities"]
    if not isinstance(expected_identities, dict) or ref not in expected_identities:
        raise ValueError("array operation requires pinned Type Pack identities")
    with locked_codec_bindings(
        manifest_path, typed.type_packs, expected_identities=expected_identities
    ) as bindings:
        binding = bindings[ref]
        access = binding.declaration.array_access
        if access is None:
            raise ValueError(f"Type Pack does not declare array access: {ref}")
        value = bind_value(source, spec, ctx, binding.cls)
        operation = request["operation"]
        params = request.get("params", {})
        result_spec = spec
        if operation == "index":
            result = array_item(value, params["idx"])
            result_spec = OutputSpec(
                tags=[bindings[access.element].declaration.name], storage=access.element_storage
            )
        elif operation == "slice":
            result = array_slice(value, params["start"], params["end"], params["step"])
        elif operation == "length":
            result = array_length(value)
        else:
            raise ValueError(f"unknown typed array operation: {operation}")
        with TemporaryDirectory(prefix=".typed-array-", dir=output.parent) as temp:
            staged = Path(temp) / "value"
            if operation == "length":
                staged.write_text(f"{result}\n", encoding="utf-8")
            else:
                result.validate(spec=result_spec)
                result.write(staged, spec=result_spec, io=ctx)
                storage = result_spec.storage.value
                if (
                    staged.is_symlink()
                    or (storage == "dir" and not staged.is_dir())
                    or (storage == "file" and not staged.is_file())
                ):
                    raise ValueError(f"array codec did not write a {storage} value")
                if staged.is_dir():
                    _verify_owned_directory(staged)
                    (staged / ".hololab-done").touch(exist_ok=True)
            staged.replace(output)


if __name__ == "__main__":
    run(Path(sys.argv[1]), json.load(sys.stdin))
