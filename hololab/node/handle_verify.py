"""Node-side content & structural verification for registered artifact handles.

Used when an operator requests strict content verification (e.g. Case version
re-anchoring) over ``handle_check_req`` with ``verify_content=True``.

Security & integrity invariants:
- Every checked path, symlink target, child shard entry, and traversed leaf
  MUST stay within the node's configured ``allowed_roots`` (workspace root,
  legacy workspace roots, library root). Untrusted escapes are rejected.
- ``expected_children`` names MUST be single-segment relative names (no ``/``,
  ``\\``, ``.``, ``..``, or absolute paths).
- ``expect_symlink=True`` requires the recorded path to be an actual symlink
  whose resolved target remains within ``allowed_roots``.
- Known registered type contracts (``image``, ``colmap4d``, ``colmap4d-images``,
  ``video-source``, ``point-cloud``, ``rig_timeline``) are ALWAYS enforced—
  including on fan-out aggregate dirs and dirs with ``.hololab-done``—and
  multi-tag handles must satisfy EVERY matching registered contract.
- Broken symlinks and 0-byte video/required files are always rejected.
- Unrecognized tags without ``.hololab-done`` return ``"unverifiable"`` (never
  relaxed to ``"verified"`` or ``"alive"``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

ContentStatus = Literal["verified", "invalid", "unverifiable"]

VIDEO_SUFFIXES = (".mp4", ".mov", ".mkv", ".webm")
COLMAP4D_V2_REQUIRED_FILES = ("cameras.bin", "images.bin", "points3D.bin", "manifest.json")
COLMAP4D_V1_REQUIRED_FILES = ("cameras.bin", "images.bin", "points3D.bin")
COLMAP4D_IMAGES_JSON_SIDECARS = ("image_names.json", "time_meta.json")


def _normalize_roots(allowed_roots: Sequence[Path] | None) -> tuple[Path, ...]:
    if not allowed_roots:
        return ()
    out: list[Path] = []
    for root in allowed_roots:
        try:
            resolved = Path(root).resolve()
        except OSError:
            continue
        if resolved not in out:
            out.append(resolved)
    return tuple(out)


def _is_within_roots(candidate: Path, roots: tuple[Path, ...]) -> bool:
    if not roots:
        return True
    return any(candidate == root or candidate.is_relative_to(root) for root in roots)


def _check_path_containment(path: Path, roots: tuple[Path, ...], *, label: str) -> str | None:
    """Verify both the lexical path location and its resolved target stay within ``roots``."""
    if not roots:
        return None
    lexical = Path(os.path.abspath(os.path.normpath(str(path))))
    # Check lexical parent containment (handles symlinks whose link itself lives in workspace)
    try:
        link_parent = lexical.parent.resolve()
        link_loc = link_parent / lexical.name
    except OSError as exc:
        return f"{label}: cannot resolve parent path: {exc}"
    if not _is_within_roots(link_loc, roots):
        return f"{label}: path escapes allowed node roots: {path}"
    try:
        resolved = path.resolve()
    except OSError as exc:
        return f"{label}: cannot resolve target path: {exc}"
    if not _is_within_roots(resolved, roots):
        return f"{label}: resolved target escapes allowed node roots: {path}"
    return None


def _is_valid_single_child_name(name: str) -> bool:
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    p = Path(name)
    return not p.is_absolute() and p.name == name


def _non_dot_entries(directory: Path) -> list[Path]:
    return sorted(c for c in directory.iterdir() if not c.name.startswith("."))


def _validate_directory_entries(
    directory: Path,
    roots: tuple[Path, ...],
    *,
    label: str,
    require_non_empty: bool = True,
    leaf_file_roots: tuple[Path, ...] = (),
) -> tuple[list[Path], str | None]:
    """Return non-dot entries after rejecting broken symlinks, root escapes, and empty dirs."""
    try:
        entries = _non_dot_entries(directory)
    except OSError as exc:
        return [], f"{label}: cannot list directory: {exc}"
    if require_non_empty and not entries:
        return [], f"{label}: directory is empty (no non-dot content entries)"

    file_roots = leaf_file_roots or roots
    has_real_content = False
    for entry in entries:
        if entry.is_symlink() and not entry.exists():
            return [], f"{label}: contains broken symlink {entry.name!r}"
        check_roots = file_roots if (entry.is_symlink() and entry.is_file()) else roots
        esc = _check_path_containment(entry, check_roots, label=f"{label}/{entry.name}")
        if esc is not None:
            return [], esc
        try:
            if entry.is_file():
                if entry.stat().st_size > 0:
                    has_real_content = True
            elif entry.is_dir():
                sub_entries = _non_dot_entries(entry)
                if any(s.is_symlink() and not s.exists() for s in sub_entries):
                    return [], f"{label}/{entry.name}: contains broken symlink"
                if sub_entries:
                    has_real_content = True
        except OSError as exc:
            return [], f"{label}/{entry.name}: stat error: {exc}"

    if require_non_empty and not has_real_content:
        return [], f"{label}: directory has no non-empty valid content entries"
    return entries, None


def _collect_leaves(
    root: Path,
    depth: int,
    roots: tuple[Path, ...],
    *,
    leaf_file_roots: tuple[Path, ...] = (),
) -> tuple[list[Path], str | None]:
    """Descend ``depth`` collection layers; reject missing, broken symlinks, escapes, or empty dirs."""
    leaves: list[Path] = []
    file_roots = leaf_file_roots or roots

    def _visit(current: Path, remaining: int) -> str | None:
        if current.is_symlink() and not current.exists():
            return f"broken symlink: {current.name}"
        if not current.exists():
            return f"missing path: {current.name}"
        check_roots = (
            file_roots if (remaining == 0 and current.is_symlink() and current.is_file()) else roots
        )
        esc = _check_path_containment(current, check_roots, label=current.name)
        if esc is not None:
            return esc
        if remaining == 0:
            leaves.append(current)
            return None
        if not current.is_dir():
            return f"expected collection directory ({remaining} layer(s) left), got {current.name}"
        try:
            children = _non_dot_entries(current)
        except OSError as exc:
            return f"cannot list collection directory {current.name}: {exc}"
        if not children:
            return f"empty collection directory ({remaining} layer(s) left): {current.name}"
        for child in children:
            err = _visit(child, remaining - 1)
            if err is not None:
                return err
        return None

    err = _visit(root, depth)
    return leaves, err


def _is_valid_json_file(path: Path, roots: tuple[Path, ...]) -> bool:
    if path.is_symlink() and not path.exists():
        return False
    if not path.is_file():
        return False
    if _check_path_containment(path, roots, label=path.name) is not None:
        return False
    try:
        if path.stat().st_size == 0:
            return False
        json.loads(path.read_text(encoding="utf-8"))
        return True
    except (OSError, ValueError):
        return False


def _verify_image_dir(
    target: Path, array_depth: int, roots: tuple[Path, ...], leaf_file_roots: tuple[Path, ...] = ()
) -> tuple[ContentStatus, str]:
    if array_depth < 1:
        return (
            "unverifiable",
            "arrayed image directory missing declared array_depth (>=1) for contract validation",
        )
    leaves, err = _collect_leaves(target, array_depth, roots, leaf_file_roots=leaf_file_roots)
    if err is not None:
        return ("invalid", f"image array check failed: {err}")
    if not leaves:
        return ("invalid", "image array contains no image leaves")
    from hololab.manifest.data_contract import ContractError
    from hololab.types.image.contract import _check_image_leaf

    for leaf in leaves:
        try:
            _check_image_leaf(leaf, label="handle.image")
        except (ContractError, OSError) as exc:
            return ("invalid", f"image leaf contract failed: {exc}")
    return ("verified", f"verified via image contract ({len(leaves)} valid image leaf(s))")


def _check_non_empty_file(path: Path, roots: tuple[Path, ...], *, label: str) -> str | None:
    if path.is_symlink() and not path.exists():
        return f"{label}: broken symlink {path.name!r}"
    if not path.is_file():
        return f"{label}: missing required file {path.name!r}"
    esc = _check_path_containment(path, roots, label=f"{label}/{path.name}")
    if esc is not None:
        return esc
    try:
        if path.stat().st_size == 0:
            return f"{label}: empty required file {path.name!r}"
    except OSError as exc:
        return f"{label}: stat error on {path.name!r}: {exc}"
    return None


def _verify_colmap4d_leaf(leaf: Path, roots: tuple[Path, ...]) -> str | None:
    if not leaf.is_dir():
        return f"colmap4d leaf is not a directory: {leaf.name}"

    images_dir = leaf / "images"
    if images_dir.is_symlink() and not images_dir.exists():
        return f"colmap4d images/ is a broken symlink in {leaf.name}"
    if not images_dir.is_dir():
        return f"colmap4d missing images/ directory in {leaf.name}"
    esc = _check_path_containment(images_dir, roots, label=f"{leaf.name}/images")
    if esc is not None:
        return esc
    _img_entries, img_err = _validate_directory_entries(
        images_dir, roots, label=f"colmap4d({leaf.name})/images", require_non_empty=True
    )
    if img_err is not None:
        return img_err

    # Official COLMAP4D v2 layout: root cameras.bin, images.bin, points3D.bin, manifest.json.
    v2_errors = [
        err
        for fname in COLMAP4D_V2_REQUIRED_FILES
        if (err := _check_non_empty_file(leaf / fname, roots, label=f"colmap4d({leaf.name})"))
        is not None
    ]
    if not v2_errors:
        if not _is_valid_json_file(leaf / "manifest.json", roots):
            return f"colmap4d invalid JSON in manifest.json ({leaf.name})"
        return None

    # Official COLMAP4D v1 layout (e.g. ftgspp-init-tracks supervisions): sparse/0/{cameras,images,points3D}.bin.
    sparse0 = leaf / "sparse" / "0"
    if (
        sparse0.is_dir()
        and _check_path_containment(sparse0, roots, label=f"{leaf.name}/sparse/0") is None
    ):
        v1_errors = [
            err
            for fname in COLMAP4D_V1_REQUIRED_FILES
            if (
                err := _check_non_empty_file(
                    sparse0 / fname, roots, label=f"colmap4d-v1({leaf.name})"
                )
            )
            is not None
        ]
        if not v1_errors:
            return None

    return v2_errors[0]


def _verify_colmap4d_dir(
    target: Path, array_depth: int, roots: tuple[Path, ...], leaf_file_roots: tuple[Path, ...] = ()
) -> tuple[ContentStatus, str]:
    leaves, err = _collect_leaves(target, array_depth, roots, leaf_file_roots=leaf_file_roots)
    if err is not None:
        return ("invalid", f"colmap4d collection check failed: {err}")
    for leaf in leaves:
        leaf_err = _verify_colmap4d_leaf(leaf, roots)
        if leaf_err is not None:
            return ("invalid", leaf_err)
    return ("verified", f"verified via colmap4d bundle contract ({len(leaves)} bundle(s))")


def _run_colmap4d_images_summary(leaf: Path) -> dict | None:
    from hololab.type_registry import registry

    registry.refresh()
    defn = registry.get("colmap4d-images")
    if defn is not None and defn.declaration.get("summary"):
        return defn.call("summary", leaf, "dir")
    return None


def _verify_colmap4d_images_contract(
    target: Path, array_depth: int, roots: tuple[Path, ...], leaf_file_roots: tuple[Path, ...] = ()
) -> tuple[ContentStatus, str]:
    leaves, err = _collect_leaves(target, array_depth, roots, leaf_file_roots=leaf_file_roots)
    if err is not None:
        return ("invalid", f"colmap4d-images collection check failed: {err}")
    for leaf in leaves:
        if not leaf.is_dir():
            return ("invalid", f"colmap4d-images leaf is not a directory: {leaf.name}")
        for sidecar in COLMAP4D_IMAGES_JSON_SIDECARS:
            if not _is_valid_json_file(leaf / sidecar, roots):
                return ("invalid", f"colmap4d-images missing or invalid {sidecar!r} in {leaf.name}")
        tb_err = _check_non_empty_file(
            leaf / "times.bin", roots, label=f"colmap4d-images({leaf.name})"
        )
        if tb_err is not None:
            return ("invalid", tb_err)
        img_sub = leaf / "images"
        if img_sub.is_dir():
            _, img_err = _validate_directory_entries(
                img_sub, roots, label=f"colmap4d-images({leaf.name})/images", require_non_empty=True
            )
            if img_err is not None:
                return ("invalid", img_err)
        info = _run_colmap4d_images_summary(leaf)
        fields = info.get("fields", {}) if isinstance(info, dict) else {}
        if (
            not isinstance(fields, dict)
            or int(fields.get("image_count", 0) or 0) <= 0
            or int(fields.get("frame_count", 0) or 0) <= 0
        ):
            return ("invalid", f"colmap4d-images official summary reported 0 images in {leaf.name}")
    return ("verified", f"verified via colmap4d-images contract ({len(leaves)} group(s))")


def _verify_video_source_dir(
    target: Path, array_depth: int, roots: tuple[Path, ...], leaf_file_roots: tuple[Path, ...] = ()
) -> tuple[ContentStatus, str]:
    leaves, err = _collect_leaves(target, array_depth, roots, leaf_file_roots=leaf_file_roots)
    if err is not None:
        return ("invalid", f"video-source collection check failed: {err}")
    for leaf in leaves:
        if not leaf.is_dir():
            return ("invalid", f"video-source leaf is not a directory: {leaf.name}")
        entries, ent_err = _validate_directory_entries(
            leaf,
            roots,
            label=f"video-source({leaf.name})",
            require_non_empty=True,
            leaf_file_roots=leaf_file_roots,
        )
        if ent_err is not None:
            return ("invalid", ent_err)
        videos = [f for f in entries if f.is_file() and f.suffix.lower() in VIDEO_SUFFIXES]
        if not videos:
            return (
                "invalid",
                f"video-source contains no video file ({VIDEO_SUFFIXES}) in {leaf.name}",
            )
        zero_videos = [v.name for v in videos if v.stat().st_size == 0]
        if zero_videos:
            return (
                "invalid",
                f"video-source contains 0-byte video file(s) {zero_videos} in {leaf.name}",
            )
    return ("verified", f"verified via video-source contract ({len(leaves)} dir(s))")


def _verify_point_cloud_dir(
    target: Path, array_depth: int, roots: tuple[Path, ...], leaf_file_roots: tuple[Path, ...] = ()
) -> tuple[ContentStatus, str]:
    leaves, err = _collect_leaves(target, array_depth, roots, leaf_file_roots=leaf_file_roots)
    if err is not None:
        return ("invalid", f"point-cloud collection check failed: {err}")
    from hololab.type_registry import registry

    registry.refresh()
    defn = registry.get("point-cloud")
    if defn is None or not defn.declaration.get("summary"):
        return ("unverifiable", "point-cloud type summary hook unavailable")
    for leaf in leaves:
        if not leaf.is_dir():
            return ("invalid", f"point-cloud leaf is not a directory: {leaf.name}")
        _, ent_err = _validate_directory_entries(
            leaf, roots, label=f"point-cloud({leaf.name})", require_non_empty=True
        )
        if ent_err is not None:
            return ("invalid", ent_err)
        res = defn.call("summary", leaf, "dir")
        counts = res.get("counts") if isinstance(res, dict) else None
        if not isinstance(counts, dict) or counts.get("count") is None:
            return (
                "invalid",
                f"point-cloud official probe failed (missing/invalid points3D.txt) in {leaf.name}",
            )
    return ("verified", f"verified via point-cloud official probe ({len(leaves)} dir(s))")


def _verify_rig_timeline_dir(
    target: Path, array_depth: int, roots: tuple[Path, ...], leaf_file_roots: tuple[Path, ...] = ()
) -> tuple[ContentStatus, str]:
    leaves, err = _collect_leaves(target, array_depth, roots, leaf_file_roots=leaf_file_roots)
    if err is not None:
        return ("invalid", f"rig_timeline collection check failed: {err}")
    for leaf in leaves:
        if not leaf.is_dir():
            return ("invalid", f"rig_timeline leaf is not a directory: {leaf.name}")
        _, ent_err = _validate_directory_entries(
            leaf, roots, label=f"rig_timeline({leaf.name})", require_non_empty=True
        )
        if ent_err is not None:
            return ("invalid", ent_err)
        if not _is_valid_json_file(leaf / "report.json", roots):
            return ("invalid", f"rig_timeline missing or invalid report.json in {leaf.name}")
        viz_ok = any(
            _check_non_empty_file(leaf / name, roots, label=f"rig_timeline({leaf.name})") is None
            for name in ("exposure_timeline_zoom.html", "exposure_timeline_full.png")
        )
        if not viz_ok:
            return ("invalid", f"rig_timeline missing non-empty timeline artifact in {leaf.name}")
    return ("verified", f"verified via rig_timeline contract ({len(leaves)} dir(s))")


_REGISTERED_DIR_VALIDATORS = (
    ("image", _verify_image_dir),
    ("colmap4d", _verify_colmap4d_dir),
    ("colmap4d-images", _verify_colmap4d_images_contract),
    ("video-source", _verify_video_source_dir),
    ("point-cloud", _verify_point_cloud_dir),
    ("rig_timeline", _verify_rig_timeline_dir),
)


def verify_handle_content(
    target: Path | None,
    raw_path: Path,
    storage: str,
    base_state: str,
    *,
    tags: list[str],
    array_depth: int = 0,
    expected_children: list[str] | None = None,
    expect_symlink: bool = False,
    allowed_roots: Sequence[Path] | None = None,
    leaf_file_allowed_roots: Sequence[Path] | None = None,
) -> tuple[ContentStatus, str]:
    """Strictly verify on-disk artifact content and root containment per HoloLab contracts."""
    roots = _normalize_roots(allowed_roots)
    leaf_roots = _normalize_roots([*roots, *(leaf_file_allowed_roots or ())]) if roots else ()
    if target is None or base_state == "dead":
        return ("invalid", "path missing, broken symlink, or wrong storage type on node")

    # Enforce allowed workspace/library root containment on both raw_path and resolved target.
    raw_esc = _check_path_containment(raw_path, roots, label="handle.raw_path")
    if raw_esc is not None:
        return ("invalid", raw_esc)
    tgt_esc = _check_path_containment(target, roots, label="handle.target")
    if tgt_esc is not None:
        return ("invalid", tgt_esc)

    if expect_symlink:
        if not raw_path.is_symlink():
            return ("invalid", "expected symlink view, got non-symlink path")
        if not raw_path.exists():
            return ("invalid", "broken symlink view")

    if storage == "file":
        if not target.is_file():
            return ("invalid", "expected file handle on disk")
        try:
            if target.stat().st_size == 0:
                return ("invalid", "file handle is 0 bytes")
        except OSError as exc:
            return ("invalid", f"stat failed on file handle: {exc}")
        if "image" in tags:
            from hololab.manifest.data_contract import ContractError
            from hololab.types.image.contract import check_image_header

            try:
                check_image_header(target, label="handle.image")
            except (ContractError, OSError) as exc:
                return ("invalid", f"image file header invalid: {exc}")
        return ("verified", "verified non-empty file handle")

    # storage == "dir"
    if not target.is_dir():
        return ("invalid", "expected directory handle on disk")

    _, root_err = _validate_directory_entries(
        target, roots, label="handle", require_non_empty=True, leaf_file_roots=leaf_roots
    )
    if root_err is not None:
        return ("invalid", root_err)

    # Fan-out aggregate parent container: validate every expected shard name & entry strictly,
    # then continue into registered type contracts (NEVER short-circuit type/content validation!).
    if expected_children:
        for eid in expected_children:
            if not _is_valid_single_child_name(eid):
                return ("invalid", f"invalid fan-out shard element name {eid!r}")
            child = target / eid
            if child.is_symlink() and not child.exists():
                return ("invalid", f"broken symlink for expected fan-out shard {eid!r}")
            if not child.exists():
                return ("invalid", f"missing expected fan-out shard entry {eid!r}")
            c_esc = _check_path_containment(child, roots, label=f"fanout/{eid}")
            if c_esc is not None:
                return ("invalid", c_esc)
            try:
                if child.is_dir():
                    _, ch_err = _validate_directory_entries(
                        child,
                        roots,
                        label=f"fanout/{eid}",
                        require_non_empty=True,
                        leaf_file_roots=leaf_roots,
                    )
                    if ch_err is not None:
                        return ("invalid", ch_err)
                elif child.is_file():
                    if child.stat().st_size == 0:
                        return ("invalid", f"0-byte expected fan-out shard file {eid!r}")
                else:
                    return ("invalid", f"unexpected entry type for fan-out shard {eid!r}")
            except OSError as exc:
                return ("invalid", f"cannot inspect fan-out shard {eid!r}: {exc}")

    # Enforce EVERY matching registered type contract — regardless of .hololab-done or fan-out!
    tag_set = set(tags)
    matched_reasons: list[str] = []
    for tag_name, validator in _REGISTERED_DIR_VALIDATORS:
        if tag_name not in tag_set:
            continue
        effective_depth = array_depth
        if expected_children and effective_depth < 1:
            effective_depth = 1
        c_status, c_reason = validator(target, effective_depth, roots, leaf_roots)
        if c_status != "verified":
            return (c_status, c_reason)
        matched_reasons.append(c_reason)

    if matched_reasons:
        return ("verified", "; ".join(matched_reasons))

    # No registered type contract matched:
    # - For fan-out aggregate parent with unknown tag, require every expected shard dir to carry .hololab-done.
    if expected_children:
        for eid in expected_children:
            child = target / eid
            if child.is_dir() and not (child / ".hololab-done").exists():
                return (
                    "unverifiable",
                    f"fan-out shard {eid!r} missing .hololab-done and no registered validator for tags={tags!r}",
                )
        return (
            "verified",
            f"fan-out aggregate verified: all {len(expected_children)} shard(s) have .hololab-done and valid content",
        )

    # - For non-fan-out unknown tag, require .hololab-done marker (with valid non-empty content verified above).
    if base_state == "alive":
        return ("verified", "verified via .hololab-done marker and valid non-empty content")

    return (
        "unverifiable",
        f"missing .hololab-done marker and no registered content validator for tags={tags!r}",
    )
