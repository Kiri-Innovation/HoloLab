"""Non-fanout group-array driver for community/image-undistort-colmap4d@0.7.0.

Processes an ordered array of COLMAP4D timed image groups sequentially in a
single invocation by reusing the unchanged ``timed_entry`` worker and params.
Validates fixed-rig identity (position, image_id, alias, capId) and full
calibration equality (intrinsics, extrinsics, names/IDs, frames/rigs, and all
other non-provenance calibration files) across every group while ignoring only
known per-group provenance fields.

Outputs:
  - ``cams``: real scalar PINHOLE ``colmap-cams`` bundle
  - ``images``: explicit ``arrayed<image>[group, cam]``
  - ``timed_images``: explicit ``arrayed<colmap4d-images>[group]``
"""

from __future__ import annotations

import json
import shutil
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import timed_entry
from array_positions import encode_position, enumerate_array_entries
from position_model import camera_rows, read_images

KNOWN_TIME_META_PROVENANCE_KEYS = frozenset({"grid_index"})
KNOWN_RIG_MEMBER_PROVENANCE_KEYS = frozenset({"source_image_id", "source_name"})
KNOWN_CAMS_PROVENANCE_FILES = frozenset({".hololab-done", ".hololab-metadata.json"})
SIDECAR_FILES = ("image_names.json", "times.bin", "time_meta.json")


def _validate_non_overlapping_paths(inputs: list[Path], outputs: list[Path]) -> None:
    resolved_in = [p.resolve() for p in inputs]
    resolved_out = [p.resolve() for p in outputs]
    for out_path in resolved_out:
        for in_path in resolved_in:
            if out_path.is_relative_to(in_path) or in_path.is_relative_to(out_path):
                raise ValueError(f"output path {out_path} must not overlap input path {in_path}")
    for idx, out_a in enumerate(resolved_out):
        for out_b in resolved_out[idx + 1 :]:
            if out_a.is_relative_to(out_b) or out_b.is_relative_to(out_a):
                raise ValueError(f"output paths must be disjoint: {out_a} vs {out_b}")


def validate_group_meta(
    group_dir: Path,
    cams_rows: list[tuple[list[str], str]],
) -> tuple[tuple[tuple[int, int, str, str], ...], str, dict]:
    """Validate fixed-rig identity and return a provenance-stripped signature."""
    meta = timed_entry.read_object(group_dir / "time_meta.json")
    domain = meta.get("clock_domain")
    if (
        meta.get("colmap4d_spec", "1.0") != "1.0"
        or meta.get("time_unit", "ns") != "ns"
        or meta.get("time_convention") != "mid_exposure"
        or not isinstance(domain, str)
        or not domain.strip()
        or domain.strip() != domain
    ):
        raise ValueError(
            f"{group_dir}: expected COLMAP4D v1 ns mid_exposure with a non-empty clock_domain"
        )

    rig = meta.get("rig_members")
    if not isinstance(rig, list) or len(rig) != len(cams_rows):
        raise ValueError(
            f"{group_dir}: rig_members must be a list of {len(cams_rows)} camera slots"
        )

    rig_identity: list[tuple[int, int, str, str]] = []
    aliases: set[str] = set()
    cap_ids: set[str] = set()
    original_positions: set[int] = set()
    normalized_rig: list[dict] = []

    for pos, (item, (row, _obs)) in enumerate(zip(rig, cams_rows, strict=True)):
        if not isinstance(item, dict):
            raise ValueError(f"{group_dir}: rig_members[{pos}] must be a JSON object")
        position = item.get("position")
        image_id = item.get("image_id")
        alias = item.get("alias")
        cap_id = item.get("capId")
        if type(position) is not int or position != pos:
            raise ValueError(
                f"{group_dir}: rig_members[{pos}].position={position!r} must equal {pos}"
            )
        if type(image_id) is not int or str(image_id) != row[0]:
            raise ValueError(
                f"{group_dir}: rig_members[{pos}].image_id={image_id!r} "
                f"does not match calibration IMAGE_ID={row[0]}"
            )
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError(f"{group_dir}: rig_members[{pos}].alias must be a non-empty string")
        if not isinstance(cap_id, str) or not cap_id.strip():
            raise ValueError(f"{group_dir}: rig_members[{pos}].capId must be a non-empty string")
        if alias in aliases:
            raise ValueError(f"{group_dir}: duplicate rig_members alias {alias!r}")
        if cap_id in cap_ids:
            raise ValueError(f"{group_dir}: duplicate rig_members capId {cap_id!r}")
        aliases.add(alias)
        cap_ids.add(cap_id)

        if "original_position" in item:
            orig_pos = item["original_position"]
            if type(orig_pos) is not int or orig_pos < 0 or orig_pos in original_positions:
                raise ValueError(
                    f"{group_dir}: rig_members[{pos}].original_position={orig_pos!r} "
                    "must be a unique nonnegative integer"
                )
            original_positions.add(orig_pos)

        rig_identity.append((position, image_id, alias, cap_id))
        normalized_rig.append(
            {
                key: value
                for key, value in item.items()
                if key not in KNOWN_RIG_MEMBER_PROVENANCE_KEYS
            }
        )

    normalized_meta = {
        key: (normalized_rig if key == "rig_members" else value)
        for key, value in meta.items()
        if key not in KNOWN_TIME_META_PROVENANCE_KEYS
    }
    return tuple(rig_identity), domain, normalized_meta


def assert_group_meta_equal(
    baseline: tuple[tuple[tuple[int, int, str, str], ...], str, dict],
    current: tuple[tuple[tuple[int, int, str, str], ...], str, dict],
    group_index: int,
    group_dir: Path,
) -> None:
    """Fail if fixed-rig identity or any non-provenance time_meta field disagrees."""
    base_rig, base_domain, base_meta = baseline
    curr_rig, curr_domain, curr_meta = current

    if curr_rig != base_rig:
        for pos, (b_slot, c_slot) in enumerate(zip(base_rig, curr_rig, strict=True)):
            if b_slot != c_slot:
                raise ValueError(
                    f"group {group_index} ({group_dir.name}): fixed rig mismatch at slot {pos}: "
                    f"expected (position,image_id,alias,capId)={b_slot!r}, got {c_slot!r}"
                )
        raise ValueError(
            f"group {group_index} ({group_dir.name}): fixed rig membership differs from group 0"
        )

    if curr_domain != base_domain:
        raise ValueError(
            f"group {group_index} ({group_dir.name}): clock_domain mismatch: "
            f"expected {base_domain!r}, got {curr_domain!r}"
        )

    if curr_meta != base_meta:
        diff_keys = sorted(
            k for k in set(base_meta) | set(curr_meta) if base_meta.get(k) != curr_meta.get(k)
        )
        raise ValueError(
            f"group {group_index} ({group_dir.name}): non-provenance time_meta.json "
            f"disagreement on key(s) {diff_keys!r}"
        )


def read_calibration_snapshot(cams_dir: Path) -> dict:
    """Read and validate all non-provenance calibration files in a cams bundle."""
    files: dict[str, bytes] = {}
    for entry in sorted(cams_dir.iterdir(), key=lambda p: p.name):
        if entry.name in KNOWN_CAMS_PROVENANCE_FILES:
            continue
        if not entry.is_file() or entry.is_symlink():
            raise ValueError(
                f"{cams_dir}: unexpected non-regular entry {entry.name!r} in calibration output"
            )
        files[entry.name] = entry.read_bytes()

    for required in ("cameras.txt", "images.txt"):
        if required not in files:
            raise ValueError(f"{cams_dir}: calibration output missing {required}")

    cameras = camera_rows(cams_dir / "cameras.txt")
    images = read_images(cams_dir / "images.txt")
    for row, _obs in images:
        if int(row[8]) not in cameras:
            raise ValueError(f"{cams_dir}: images.txt references absent CAMERA_ID={row[8]}")

    return {
        "cameras": cameras,
        "images": images,
        "files": files,
    }


def assert_calibration_equal(
    baseline: dict,
    current: dict,
    group_index: int,
    group_dir: Path,
) -> None:
    """Fail if intrinsics, extrinsics, names/IDs, frames/rigs, or any other
    non-provenance calibration file disagrees between group 0 and group_index."""
    base_files = baseline["files"]
    curr_files = current["files"]

    if set(base_files) != set(curr_files):
        missing = sorted(set(base_files) - set(curr_files))
        extra = sorted(set(curr_files) - set(base_files))
        raise ValueError(
            f"group {group_index} ({group_dir.name}): calibration file set mismatch "
            f"(missing={missing!r}, extra={extra!r})"
        )

    if (
        current["cameras"] != baseline["cameras"]
        or curr_files["cameras.txt"] != base_files["cameras.txt"]
    ):
        raise ValueError(
            f"group {group_index} ({group_dir.name}): calibration intrinsics (cameras.txt) "
            "disagree with group 0"
        )

    if (
        current["images"] != baseline["images"]
        or curr_files["images.txt"] != base_files["images.txt"]
    ):
        raise ValueError(
            f"group {group_index} ({group_dir.name}): calibration extrinsics/names/IDs (images.txt) "
            "disagree with group 0"
        )

    for aux in ("frames.txt", "rigs.txt"):
        if aux in base_files and curr_files[aux] != base_files[aux]:
            raise ValueError(
                f"group {group_index} ({group_dir.name}): calibration {aux} disagrees with group 0"
            )

    for name in sorted(base_files):
        if name in ("cameras.txt", "images.txt", "frames.txt", "rigs.txt"):
            continue
        if curr_files[name] != base_files[name]:
            raise ValueError(
                f"group {group_index} ({group_dir.name}): calibration artifact {name!r} "
                "disagrees with group 0"
            )


def verify_preserved_sidecars(
    source_group: Path,
    output_group: Path,
    group_index: int,
) -> None:
    """Verify original filenames and ns time/clock sidecars were preserved verbatim."""
    for name in SIDECAR_FILES:
        src_bytes = (source_group / name).read_bytes()
        dst_path = output_group / name
        if not dst_path.is_file() or dst_path.read_bytes() != src_bytes:
            raise ValueError(
                f"group {group_index} ({source_group.name}): output sidecar {name} "
                "does not match input verbatim"
            )
    names = timed_entry.read_object(output_group / "image_names.json")
    expected_files = set(names.values())
    actual_entries = list((output_group / "images").iterdir())
    actual_files = {p.name for p in actual_entries if p.is_file() and p.stat().st_size > 0}
    if len(actual_entries) != len(expected_files) or actual_files != expected_files:
        raise ValueError(
            f"group {group_index} ({source_group.name}): output timed_images/images "
            "filenames do not match preserved image_names.json"
        )


def _replace_dir(staged: Path, target: Path) -> None:
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.is_file():
            target.unlink()
        else:
            shutil.rmtree(target)
    staged.rename(target)


def run(config: dict, *, group_runner=None) -> int:
    if group_runner is None:
        group_runner = timed_entry.run

    inputs, outputs, params = (config[key] for key in ("inputs", "outputs", "params"))
    cams_in = Path(inputs["cams"])
    timed_in = Path(inputs["timed_images"])
    cams_out = Path(outputs["cams"])
    images_out = Path(outputs["images"])
    timed_out = Path(outputs["timed_images"])

    _validate_non_overlapping_paths(
        [cams_in, timed_in],
        [cams_out, images_out, timed_out],
    )

    if not cams_in.is_dir():
        raise ValueError(f"cams input is not a directory: {cams_in}")
    if not timed_in.is_dir():
        raise ValueError(f"timed_images input is not a directory: {timed_in}")

    group_dirs = enumerate_array_entries(timed_in)
    if not group_dirs or any(not p.is_dir() for p in group_dirs):
        raise ValueError("timed_images must be a nonempty array of group directories")

    # Validate scalar calibration prior and every group's fixed-rig identity up front.
    camera_rows(cams_in / "cameras.txt")
    cams_rows = read_images(cams_in / "images.txt")

    baseline_meta = None
    for group_index, group_dir in enumerate(group_dirs):
        timed_entry.validate(group_dir, cams_in)
        meta_sig = validate_group_meta(group_dir, cams_rows)
        if group_index == 0:
            baseline_meta = meta_sig
        else:
            assert_group_meta_equal(baseline_meta, meta_sig, group_index, group_dir)

    scratch_root = Path(config["scratch"])
    scratch_root.mkdir(parents=True, exist_ok=True)
    staging_base = Path(config["staging"]) if config.get("staging") else scratch_root
    staging_base.mkdir(parents=True, exist_ok=True)

    for out_dir in (cams_out, images_out, timed_out):
        out_dir.parent.mkdir(parents=True, exist_ok=True)
    (cams_out / ".hololab-done").unlink(missing_ok=True)

    with ExitStack() as stack:
        stage_cams_root = Path(
            stack.enter_context(TemporaryDirectory(dir=cams_out.parent, prefix=".undistort-cams-"))
        )
        stage_images_tmp = Path(
            stack.enter_context(
                TemporaryDirectory(dir=images_out.parent, prefix=".undistort-images-")
            )
        )
        stage_timed_tmp = Path(
            stack.enter_context(
                TemporaryDirectory(dir=timed_out.parent, prefix=".undistort-timed-")
            )
        )
        work_scratch_root = Path(
            stack.enter_context(TemporaryDirectory(dir=scratch_root, prefix="groups-scratch-"))
        )
        work_staging_root = Path(
            stack.enter_context(TemporaryDirectory(dir=staging_base, prefix="groups-staging-"))
        )

        stage_images = stage_images_tmp / "images"
        stage_timed = stage_timed_tmp / "timed_images"
        stage_images.mkdir()
        stage_timed.mkdir()

        scalar_cams_dir = stage_cams_root / "scalar"
        baseline_cams = None

        for group_index, group_dir in enumerate(group_dirs):
            pos_name = encode_position(group_index)
            group_cams = (
                scalar_cams_dir if group_index == 0 else stage_cams_root / f"check_{pos_name}"
            )
            group_images = stage_images / pos_name
            group_timed = stage_timed / pos_name
            group_scratch = work_scratch_root / pos_name
            group_staging = work_staging_root / pos_name
            group_scratch.mkdir(parents=True, exist_ok=True)
            group_staging.mkdir(parents=True, exist_ok=True)

            sub_config = {
                "inputs": {
                    "cams": str(cams_in),
                    "timed_images": str(group_dir),
                },
                "outputs": {
                    "cams": str(group_cams),
                    "images": str(group_images),
                    "timed_images": str(group_timed),
                },
                "params": dict(params),
                "scratch": str(group_scratch),
                "staging": str(group_staging),
            }
            status = group_runner(sub_config)
            shutil.rmtree(group_scratch, ignore_errors=True)
            shutil.rmtree(group_staging, ignore_errors=True)
            if status:
                return int(status)

            verify_preserved_sidecars(group_dir, group_timed, group_index)
            current_cams = read_calibration_snapshot(group_cams)
            if group_index == 0:
                baseline_cams = current_cams
            else:
                assert_calibration_equal(baseline_cams, current_cams, group_index, group_dir)
                shutil.rmtree(group_cams)

        _replace_dir(stage_images, images_out)
        _replace_dir(stage_timed, timed_out)
        _replace_dir(scalar_cams_dir, cams_out)

    print(
        f"[image-undistort-colmap4d/0.7.0] done -> scalar cams + "
        f"images[group={len(group_dirs)},cam={len(cams_rows)}] + "
        f"timed_images[group={len(group_dirs)}]",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run(json.load(sys.stdin)))
    except (OSError, ValueError) as exc:
        sys.exit(f"image-undistort-colmap4d: {exc}")
