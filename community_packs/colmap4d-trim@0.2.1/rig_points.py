"""Trackless rig-merge-colmap4d 0.1.2 initialization point contract."""

import json
import math
import struct

# The upstream writer emits fixed-size COLMAP binary records with zero track
# length. Copy validated records verbatim to preserve their geometry and error.
COUNT = struct.Struct("<Q")
POINT = struct.Struct("<QdddBBBdQ")
BATCH = 32768


def select_groups(source, images, selected, meta):
    policy = dict(
        source="none",
        semantics="temporally_unbounded",
        group_provenance="rig_groups.json",
        output_tracks="empty",
    )
    claim = meta.get("initialization_point_time")
    if (
        not isinstance(claim, dict)
        or any(claim.get(k) != v for k, v in policy.items())
        or meta.get("time_unit") != "ns"
        or meta.get("time_convention") != "mid_exposure"
        or "points_t_method" in meta
    ):
        raise ValueError("Missing points_t and explicit trackless rig initialization contract")
    devices = meta.get("devices")
    report_path = source / "rig_groups.json"
    if not isinstance(devices, dict) or not devices or not report_path.is_file():
        raise ValueError("Rig initialization requires devices and rig_groups.json")
    report = json.loads(report_path.read_text())
    if not isinstance(report, list) or not report:
        raise ValueError("Expected a nonempty rig_groups.json array")

    width = len(devices)
    covered = set()
    kept = []
    ranges = []
    previous_group, previous_grid, previous_end = -1, -1, 1
    contiguous = True
    for row in report:
        if not isinstance(row, dict):
            raise ValueError("Invalid rig group row")
        group, grid, start, count = (
            row.get(k) for k in ("group", "grid_index", "first_point_id", "points")
        )
        if (
            type(group) is not int
            or group <= previous_group
            or type(grid) is not int
            or grid <= previous_grid
            or type(count) is not int
            or count < 0
            or row.get("input_observations_checked") is not False
        ):
            raise ValueError("Invalid rig group identity or point count")
        contiguous = contiguous and group == previous_group + 1
        if count:
            if (
                type(start) is not int
                or start < previous_end
                or start + count > 2**64 - 1
                or (contiguous and start != previous_end)
            ):
                raise ValueError(f"Invalid point ID range for rig group {group}")
            previous_end = start + count
            contiguous = True
        elif start is not None:
            raise ValueError(f"Unexpected first point ID for empty rig group {group}")
        previous_group, previous_grid = group, grid

        members = row.get("rig_members")
        if not isinstance(members, list) or len(members) != width:
            raise ValueError(f"Invalid rig members for group {group}")
        positions, caps, aliases, ids = set(), set(), set(), set()
        for member in members:
            if not isinstance(member, dict):
                raise ValueError(f"Invalid rig member for group {group}")
            pos, iid, cap, alias = (
                member.get(k) for k in ("position", "image_id", "capId", "alias")
            )
            if (
                type(pos) is not int
                or not 0 <= pos < width
                or pos in positions
                or type(iid) is not int
                or iid != pos + 1
                or not isinstance(cap, str)
                or not cap
                or cap in caps
                or not isinstance(alias, str)
                or not alias
                or alias in aliases
            ):
                raise ValueError(f"Invalid rig member identity for group {group}")
            # Upstream IMAGE_ID is group * rig width + position + 1, while
            # rig_members.image_id is local to the original group bundle.
            global_id = group * width + iid
            image = images.get(global_id)
            device = devices.get(cap)
            if (
                not isinstance(device, dict)
                or device.get("position") != pos
                or device.get("alias") != alias
                or image is None
                or image.name != f"{group:08d}/cam{pos:04d}.jpg"
                or image.xys
                or image.point3D_ids
            ):
                raise ValueError(f"Rig image mapping mismatch for group {group}, position {pos}")
            camera_ids = device.get("camera_ids", [device.get("shared_calibration_camera_id")])
            if camera_ids != [image.camera_id]:
                raise ValueError(f"Rig camera mapping mismatch for group {group}, position {pos}")
            positions.add(pos)
            caps.add(cap)
            aliases.add(alias)
            ids.add(global_id)
        covered.update(ids)
        in_window = ids.intersection(selected)
        if in_window and in_window != ids:
            raise ValueError(
                f"Time window cuts rig group {group}; all exposure timestamps must be inside"
            )
        if in_window:
            kept.append(row)
        if count:
            ranges.append((start, count, bool(in_window)))
    if covered != images.keys():
        raise ValueError("Rig group mapping must cover every image exactly")
    if not any(keep for _, _, keep in ranges):
        raise ValueError("Time window contains no rig initialization points")
    return kept, ranges


def validate_points(path, ranges):
    if not path.is_file():
        raise ValueError("Rig initialization requires upstream binary points3D.bin")
    count = sum(size for _, size, _ in ranges)
    with path.open("rb") as stream:
        if (
            stream.read(COUNT.size) != COUNT.pack(count)
            or path.stat().st_size != COUNT.size + count * POINT.size
        ):
            raise ValueError(
                "Binary point count or trackless record size differs from rig group ranges"
            )
        for start, size, _ in ranges:
            for offset in range(0, size, BATCH):
                length = min(BATCH, size - offset)
                block = stream.read(length * POINT.size)
                if len(block) != length * POINT.size:
                    raise ValueError("Truncated rig point file")
                for index, record in enumerate(POINT.iter_unpack(block), start + offset):
                    pid, x, y, z, _, _, _, error, track_size = record
                    if (
                        pid != index
                        or error != -1
                        or track_size
                        or not all(map(math.isfinite, (x, y, z)))
                    ):
                        raise ValueError(
                            "Point ID, geometry, error or track differs from rig contract"
                        )


def copy_points(path, target, ranges):
    count = sum(size for _, size, keep in ranges if keep)
    with path.open("rb") as source, target.open("wb") as output:
        source.seek(COUNT.size)
        output.write(COUNT.pack(count))
        for _, size, keep in ranges:
            remaining = size * POINT.size
            if not keep:
                source.seek(remaining, 1)
                continue
            while remaining:
                block = source.read(min(remaining, BATCH * POINT.size))
                if not block:
                    raise ValueError("Truncated rig point file")
                output.write(block)
                remaining -= len(block)
    return count
