"""Manifest and exact references for installable Type packs."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

TYPE_NAME = r"[a-z0-9][a-z0-9_-]{0,126}"
TYPE_VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
TYPE_REF = rf"^{TYPE_NAME}@{TYPE_VERSION}$"
TypeRef = Annotated[str, Field(pattern=TYPE_REF, max_length=192)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
MODULE = r"[A-Za-z_][A-Za-z_0-9]*"
TYPE_LOCK = ".hololab-types.json"


class ArrayAccess(BaseModel):
    """Portable signature of the logical axis implemented by the codec."""

    model_config = ConfigDict(extra="forbid", strict=True)

    axis: str = Field(pattern=rf"^{TYPE_NAME}$")
    element: TypeRef
    element_storage: Literal["dir", "file"] = "dir"
    sliceable: bool = False


class TypeIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code_sha256: Digest
    manifest_sha256: Digest
    codec_sha256: Digest


class ArrayOutputBinding(BaseModel):
    """The lock evidence needed to plan an array operation on this output."""

    model_config = ConfigDict(extra="forbid", strict=True)

    type_ref: TypeRef
    type_identities: dict[TypeRef, TypeIdentity]
    access: ArrayAccess

    @model_validator(mode="after")
    def _require_bound_types(self):
        if {self.type_ref, self.access.element} - self.type_identities.keys():
            raise ValueError("array binding requires the source and element Type Pack identities")
        return self


class TypeManifest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["Type"]
    name: str = Field(pattern=rf"^{TYPE_NAME}$")
    version: str = Field(pattern=rf"^{TYPE_VERSION}$", max_length=64)
    apiVersion: Literal["hololab.dev/v1"] = "hololab.dev/v1"
    root: Literal["."] = "."
    cold: list[str] = Field(default_factory=list, max_length=0)
    codec: str = Field(pattern=rf"^{MODULE}:{MODULE}$")
    dependencies: list[TypeRef] = Field(default_factory=list)
    array_access: ArrayAccess | None = None

    @model_validator(mode="after")
    def _check_array_element(self):
        if self.array_access and self.array_access.element not in {
            f"{self.name}@{self.version}",
            *self.dependencies,
        }:
            raise ValueError("array element must be this Type Pack or a direct dependency")
        return self


def codec_file(directory: Path, declaration: str) -> Path:
    module, _ = declaration.split(":")
    path = directory / (module + ".py")
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"missing regular Type codec module: {path}")
    return path


def check_type_version(versions: dict[str, str], ref: str) -> None:
    name, version = ref.split("@")
    if len(version) > 64:
        raise ValueError(f"invalid Type Pack version: {ref}")
    if versions.setdefault(name, version) != version:
        raise ValueError(
            f"conflicting Type Pack versions for {name}: {versions[name]} and {version}"
        )
