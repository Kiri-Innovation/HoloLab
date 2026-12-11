"""Frozen binding from a generic array operation to an installed Type Pack."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from hololab.type_pack import ArrayOutputBinding


class ArrayOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["index", "slice", "length"]
    input: str
    output: str


class LogicalArrayPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation: ArrayOperation
    source_name: str
    source_version: str
    source_node_id: str
    source_port: str
    source_manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    binding: ArrayOutputBinding
    input_tags: list[str] = Field(min_length=1)
    input_storage: Literal["file", "dir"]

    @property
    def output_tags(self):
        if self.operation.kind == "length":
            return ["int"]
        if self.operation.kind == "slice":
            return self.input_tags
        return [self.binding.access.element.split("@", 1)[0]]

    @property
    def output_storage(self):
        if self.operation.kind == "length":
            return "file"
        if self.operation.kind == "slice":
            return self.input_storage
        return self.binding.access.element_storage
