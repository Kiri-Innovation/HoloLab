"""Schema-aware comparison only; never coerce saved or execution parameters.

JSON has one number type, whereas Python preserves ``10`` versus ``10.0``.
Only a compatible, recorded float declaration permits that equivalence.
Undeclared historical values retain their exact scalar types.
"""

from __future__ import annotations

import hashlib
import json
import math
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from hololab.manifest.schema import ParamSpec, ParamType
from hololab.package_identity import canonical_name, package_key, same_package


def strict_value_equal(left: Any, right: Any) -> bool:
    """JSON equality without Python's bool/int or int/float type aliasing."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            strict_value_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            strict_value_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float) and not math.isfinite(left):
        return False
    return left == right


_catalogs: ContextVar[dict | None] = ContextVar("comparison_catalogs", default=None)
_schemas: ContextVar[dict | None] = ContextVar("comparison_schemas", default=None)


@contextmanager
def parameter_comparison_batch():
    """Reuse catalog evidence only within a synchronous graph comparison."""
    if _catalogs.get() is not None:
        yield
        return
    token = _catalogs.set({})
    schema_token = _schemas.set({})
    try:
        yield
    finally:
        _schemas.reset(schema_token)
        _catalogs.reset(token)


def _choose_declaration(matches):
    if not matches:
        return False, None
    first = matches[0]
    return True, first if all(strict_value_equal(first, pack) for pack in matches) else None


def _catalog_declaration(graph, node):
    packs = (graph.execution or {}).get("packs") or []
    cache = _catalogs.get()
    key = package_key(node.algorithm_name, node.algorithm_version)
    if cache is None:
        return _choose_declaration(
            [
                pack
                for pack in packs
                if isinstance(pack, dict)
                and package_key(pack.get("name"), pack.get("version")) == key
            ]
        )
    if id(graph) not in cache:
        by_package = {}
        for pack in packs:
            if isinstance(pack, dict):
                pack_key = package_key(pack.get("name"), pack.get("version"))
                if all(value is None or isinstance(value, str) for value in pack_key):
                    by_package.setdefault(pack_key, []).append(pack)
        # Retain the graph for the scope so an object ID cannot be reused.
        cache[id(graph)] = graph, by_package, {}
    _, by_package, resolved = cache[id(graph)]
    if key not in resolved:
        resolved[key] = _choose_declaration(by_package.get(key, []))
    return resolved[key]


def _declaration(graph, node) -> dict | None:
    execution = graph.execution or {}
    # historical_execution marks catalog backfills as legacy. They are not
    # evidence of the declaration under which the old job actually ran.
    if not execution.get("legacy"):
        present, declaration = _catalog_declaration(graph, node)
        if present:
            return declaration  # Conflicting catalog evidence precludes fallback.

    evidence = node.interface_snapshot or {}
    raw = evidence.get("declaration_json")
    if evidence.get("schemaVersion") == 1 and isinstance(raw, str):
        try:
            declaration = json.loads(raw)
            if (
                hashlib.sha256(raw.encode()).hexdigest() == evidence.get("sha256")
                and isinstance(declaration, dict)
                and same_package(
                    declaration.get("name"),
                    declaration.get("version"),
                    node.algorithm_name,
                    node.algorithm_version,
                )
            ):
                return declaration
        except ValueError:
            pass

    # Normalized code manifests deliberately omit release version. Their
    # captured code identity belongs to this frozen graph node, not a catalog
    # lookup by name (which could silently select a newer release).
    identity = node.code_identity or {}
    record = identity.get("manifest")
    manifest = record.get("normalized") if isinstance(record, dict) else None
    if (
        identity.get("sha256")
        and isinstance(manifest, dict)
        and canonical_name(manifest.get("name")) == canonical_name(node.algorithm_name)
        and ("version" not in manifest or manifest["version"] == node.algorithm_version)
    ):
        return {**manifest, "code_sha256": identity["sha256"]}
    return None


def _compatible_specs(current, node, frozen, old) -> dict[str, ParamSpec]:
    if old is None or not same_package(
        node.algorithm_name, node.algorithm_version, old.algorithm_name, old.algorithm_version
    ):
        return {}
    left, right = _declaration(current, node), _declaration(frozen, old)
    if left is None or right is None:
        return {}
    for key in ("manifest_hash", "code_sha256"):
        if left.get(key) and right.get(key) and left[key] != right[key]:
            return {}
    a, b = left.get("params"), right.get("params")
    if not isinstance(a, dict) or not isinstance(b, dict) or a.keys() != b.keys():
        return {}
    cache = _schemas.get()
    pair = (id(a), id(b))
    if cache is not None and pair in cache:
        return cache[pair][2]

    left_schema = _schema_for(a)
    right_schema = _schema_for(b) if left_schema is not None else None
    result = (
        left_schema[0]
        if left_schema is not None
        and right_schema is not None
        and strict_value_equal(left_schema[1], right_schema[1])
        else {}
    )
    if cache is not None:
        cache[pair] = (a, b, result)
    return result


def _schema_for(raw):
    cache = _schemas.get()
    if cache is not None and id(raw) in cache:
        return cache[id(raw)][1]
    try:
        parsed = {key: ParamSpec.model_validate(declaration) for key, declaration in raw.items()}
    except (ValueError, TypeError):
        resolved = None
    else:
        # Catalogs expand defaults. Keep unknown extension fields and compare
        # through the same schema parser as sparse captured manifests.
        resolved = (
            parsed,
            {
                key: {
                    "spec": parsed[key].model_dump(mode="json"),
                    "extensions": {
                        name: value
                        for name, value in declaration.items()
                        if name not in ParamSpec.model_fields
                    }
                    if isinstance(declaration, dict)
                    else {},
                }
                for key, declaration in raw.items()
            },
        )
    if cache is not None:
        cache[id(raw)] = (raw, resolved)
    return resolved


def _value_equal(left: Any, right: Any, spec: ParamSpec | None) -> bool:
    if spec is None:
        return strict_value_equal(left, right)
    if spec.type in (ParamType.FLOAT, ParamType.INT, ParamType.ARRAY):
        try:
            left = spec.decode_integer_value("comparison", left)
            right = spec.decode_integer_value("comparison", right)
        except ValueError:
            return False
    if spec.type in (ParamType.FLOAT, ParamType.INT):
        try:
            spec.validate_scalar_value("comparison", left)
            spec.validate_scalar_value("comparison", right)
        except (ValueError, OverflowError, TypeError):
            return False
        if spec.type is ParamType.FLOAT:
            # Validation excludes bool/string/nonfinite values. Python compares
            # int and float exactly, without rounding huge integers via float().
            return left == right
    if spec.type is ParamType.ARRAY:
        try:
            spec.validate_array_value("comparison", left)
            spec.validate_array_value("comparison", right)
        except (ValueError, OverflowError, TypeError):
            return False
        if left is None or right is None:
            return left is right
        element = spec.model_copy(update={"type": spec.items, "items": None, "optional": False})
        return len(left) == len(right) and all(
            _value_equal(a, b, element) for a, b in zip(left, right, strict=True)
        )
    return strict_value_equal(left, right)


def differing_parameters(current, node, frozen, old, left: dict, right: dict) -> set[str]:
    """Return changed keys, retaining missing/null and unknown historical fields."""
    specs = _compatible_specs(current, node, frozen, old)
    return {
        key
        for key in left.keys() | right.keys()
        if key not in left
        or key not in right
        or not _value_equal(left[key], right[key], specs.get(key))
    }


def parameters_equal(current, node, frozen, old, left: dict, right: dict) -> bool:
    return (
        old is not None
        and isinstance(left, dict)
        and isinstance(right, dict)
        and same_package(
            node.algorithm_name, node.algorithm_version, old.algorithm_name, old.algorithm_version
        )
        and not differing_parameters(current, node, frozen, old, left, right)
    )


def requests_equal(current, node, frozen, old, left: dict | None, right: dict | None) -> bool:
    """Only parameters get schema-aware equality; all other request facts stay strict."""
    return (
        (
            isinstance(left, dict)
            and isinstance(right, dict)
            and ("params" in left) == ("params" in right)
        )
        and strict_value_equal(
            {key: value for key, value in left.items() if key != "params"},
            {key: value for key, value in right.items() if key != "params"},
        )
        and parameters_equal(
            current, node, frozen, old, left.get("params", {}), right.get("params", {})
        )
    )
