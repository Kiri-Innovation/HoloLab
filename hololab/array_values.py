"""Position-based operations on a typed value's logical outer axis."""

from __future__ import annotations

from abc import abstractmethod
from sys import maxsize
from typing import Generic, TypeVar

from hololab.typed_values import HType

Element = TypeVar("Element", bound=HType)


class ArrayValue(HType, Generic[Element]):
    """A codec value with a logical axis independent of storage layout.

    Reading a value and obtaining its length should not decode its payloads.
    The framework supplies a validated, nonnegative, in-range position.
    """

    @classmethod
    @abstractmethod
    def element_type(cls) -> type[Element]: ...

    @abstractmethod
    def __len__(self) -> int: ...

    @abstractmethod
    def at(self, position: int) -> Element: ...


class SliceableArrayValue(ArrayValue[Element]):
    """An array value that can express an ordered subset in its own codec."""

    @abstractmethod
    def select(self, positions: range) -> SliceableArrayValue[Element]: ...


def array_length(value: ArrayValue) -> int:
    size = value.__len__()
    if type(size) is not int or not 0 <= size <= maxsize:
        raise ValueError("array length must be a nonnegative platform-sized integer")
    return size


def array_item(value: ArrayValue[Element], position: int) -> Element:
    size = array_length(value)
    if type(position) is not int or not 0 <= position < size:
        raise ValueError(f"index {position!r} out of range (array size {size})")
    item = value.at(position)
    if not isinstance(item, value.element_type()):
        raise ValueError("array codec returned an incompatible element")
    return item


def array_slice(
    value: SliceableArrayValue[Element], start: int, end: int, step: int
) -> SliceableArrayValue[Element]:
    if not isinstance(value, SliceableArrayValue):
        raise ValueError("array codec does not support slices")
    if any(type(arg) is not int for arg in (start, end, step)):
        raise ValueError("slice bounds and step must be integers")
    if start < 0 or end < -1 or step < 1:
        raise ValueError("expected start >= 0, end >= -1, and step >= 1")
    size = array_length(value)
    positions = range(min(size, start), size if end == -1 else min(size, end), step)
    selected = value.select(positions)
    if not isinstance(selected, type(value)) or array_length(selected) != len(positions):
        raise ValueError("array codec returned an incompatible slice")
    return selected
