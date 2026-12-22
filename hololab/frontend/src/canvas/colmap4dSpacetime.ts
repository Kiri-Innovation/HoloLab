/** Pure int64-ns layout engine for the optional 2D COLMAP4D Spacetime View grid.
 *
 * Design invariants:
 * - Every block corresponds 1:1 to a real Image observation (never track points or poses).
 * - Horizontal axis is exact BigInt int64 nanoseconds starting at earliest timed exposure
 *   (``minTimeNs``) and covering all timed images in a single clock domain.
 * - Vertical axis groups strictly by physical ``sensor_id`` (never by per-frame ``camera_id``
 *   intrinsics!). ``sensor_id === 0`` is valid; duplicate aliases stay separate rows keyed by
 *   ``sensor_id``; images with absent ``sensor_id`` go to ONE explicit ``unknown`` row.
 * - Untimed images are separated into ``untimedObservations`` and NEVER placed at ``t = 0``.
 * - Uniform block time width = global minimum strictly positive consecutive interval
 *   ``t[i+1] - t[i] > 0n`` across all known physical sensors (explicitly documented as a
 *   visualization width, NOT exposure duration). Coincident same-sensor observations stack
 *   into vertical sub-lanes so none are hidden.
 */

import type { Colmap4dTimeMeta, ObservationEntry } from './colmap4dPayload';
import { formatSensorLabel, parseExactNs } from './colmap4dTime';

export type SpacetimeWidthMode =
  | 'min_sensor_dt'
  | 'no_positive_interval'
  | 'unknown_sensors'
  | 'empty';

export interface SpacetimeBlock {
  obs: ObservationEntry;
  timeNs: bigint;
  /** Exact offset from minTimeNs in nanoseconds. */
  relNs: bigint;
  /** Normalized left position in [0, 1]. */
  xFrac: number;
  /** Normalized proportional width in [0, 1] (0 when no proportional interval exists). */
  widthFrac: number;
  /** Vertical sub-lane index within its row when multiple observations share identical timeNs. */
  laneIndex: number;
  /** Total coincident observations sharing (row, timeNs). */
  coincidentCount: number;
}

export interface SpacetimeRow {
  rowKey: string;
  sensorId: number | null;
  sensorName: string | null;
  label: string;
  isUnknown: boolean;
  timedCount: number;
  untimedCount: number;
  maxLanes: number;
  blocks: SpacetimeBlock[];
}

export interface SpacetimeGridModel {
  clockDomain: string | null;
  hasSensorsTable: boolean;
  totalObservations: number;
  timedCount: number;
  untimedObservations: ObservationEntry[];
  minTimeNs: bigint | null;
  maxTimeNs: bigint | null;
  spanNs: bigint | null;
  /** Domain width in ns covering [minTimeNs, maxTimeNs + blockWidthNs]. */
  domainNs: bigint | null;
  /** Uniform block visualization width in ns (null when no known same-sensor positive dt). */
  blockWidthNs: bigint | null;
  widthMode: SpacetimeWidthMode;
  widthLegend: string;
  rows: SpacetimeRow[];
}

export function formatNsCompact(ns: bigint): string {
  const abs = ns < 0n ? -ns : ns;
  if (abs >= 1_000_000_000n) {
    const ms = (abs + 500_000n) / 1_000_000n;
    return `${(ms / 1000n).toString()}.${(ms % 1000n).toString().padStart(3, '0')} s`;
  }
  if (abs >= 1_000_000n) {
    const us = (abs + 500n) / 1_000n;
    return `${(us / 1000n).toString()}.${(us % 1000n).toString().padStart(3, '0')} ms`;
  }
  if (abs >= 1_000n) {
    const wholeUs = abs / 1_000n;
    const remNs = abs % 1_000n;
    return `${wholeUs.toString()}.${remNs.toString().padStart(3, '0')} µs`;
  }
  return `${abs.toString()} ns`;
}

function bigIntFrac(num: bigint, den: bigint): number {
  if (den <= 0n) return 0;
  const scaled = (num * 1_000_000n) / den;
  return Number(scaled) / 1_000_000;
}

export function buildSpacetimeGrid(meta: Colmap4dTimeMeta): SpacetimeGridModel {
  const rawObs: ObservationEntry[] =
    Array.isArray(meta.observations) && meta.observations.length > 0
      ? meta.observations
      : (meta.unposed_images ?? []);

  const hasSensorsTable = meta.has_sensors_table === true;
  const declaredSensors = Array.isArray(meta.sensors) ? meta.sensors : [];

  const timedItems: Array<{ obs: ObservationEntry; timeNs: bigint }> = [];
  const untimedObservations: ObservationEntry[] = [];

  for (const obs of rawObs) {
    const t = parseExactNs(obs.time_ns_str, obs.time_ns);
    if (t === null) {
      untimedObservations.push(obs);
    } else {
      timedItems.push({ obs, timeNs: t });
    }
  }

  let minTimeNs: bigint | null = null;
  let maxTimeNs: bigint | null = null;
  for (const item of timedItems) {
    if (minTimeNs === null || item.timeNs < minTimeNs) minTimeNs = item.timeNs;
    if (maxTimeNs === null || item.timeNs > maxTimeNs) maxTimeNs = item.timeNs;
  }

  // Group timed & untimed counts strictly by physical sensor_id (never by camera_id!).
  const sensorNameById = new Map<number, string | null>();
  for (const s of declaredSensors) {
    sensorNameById.set(s.sensor_id, s.name ?? null);
  }

  const timedBySensor = new Map<number, Array<{ obs: ObservationEntry; timeNs: bigint }>>();
  const untimedCountBySensor = new Map<number, number>();
  const unknownTimed: Array<{ obs: ObservationEntry; timeNs: bigint }> = [];
  let unknownUntimedCount = 0;

  for (const s of declaredSensors) {
    timedBySensor.set(s.sensor_id, []);
    untimedCountBySensor.set(s.sensor_id, 0);
  }

  for (const item of timedItems) {
    const sid = item.obs.sensor_id;
    if (sid !== null && sid !== undefined) {
      if (!timedBySensor.has(sid)) {
        timedBySensor.set(sid, []);
        sensorNameById.set(sid, item.obs.sensor_name ?? null);
      }
      timedBySensor.get(sid)!.push(item);
    } else {
      unknownTimed.push(item);
    }
  }

  for (const obs of untimedObservations) {
    const sid = obs.sensor_id;
    if (sid !== null && sid !== undefined) {
      untimedCountBySensor.set(sid, (untimedCountBySensor.get(sid) ?? 0) + 1);
      if (!timedBySensor.has(sid)) {
        timedBySensor.set(sid, []);
        sensorNameById.set(sid, obs.sensor_name ?? null);
      }
    } else {
      unknownUntimedCount++;
    }
  }

  // Sort each group chronologically by exact BigInt timeNs, tie-break by image id.
  const cmpTimed = (
    a: { obs: ObservationEntry; timeNs: bigint },
    b: { obs: ObservationEntry; timeNs: bigint },
  ) => {
    if (a.timeNs < b.timeNs) return -1;
    if (a.timeNs > b.timeNs) return 1;
    return a.obs.id - b.obs.id;
  };
  for (const list of timedBySensor.values()) list.sort(cmpTimed);
  unknownTimed.sort(cmpTimed);

  // Compute global minimum strictly positive consecutive delta across all KNOWN physical sensors.
  let minPositiveDtNs: bigint | null = null;
  for (const list of timedBySensor.values()) {
    for (let i = 1; i < list.length; i++) {
      const dt = list[i].timeNs - list[i - 1].timeNs;
      if (dt > 0n && (minPositiveDtNs === null || dt < minPositiveDtNs)) {
        minPositiveDtNs = dt;
      }
    }
  }

  const spanNs = minTimeNs !== null && maxTimeNs !== null ? maxTimeNs - minTimeNs : null;

  let widthMode: SpacetimeWidthMode;
  let blockWidthNs: bigint | null = null;
  let widthLegend: string;

  if (timedItems.length === 0) {
    widthMode = 'empty';
    widthLegend = '无带时间戳的图像观测';
  } else if (minPositiveDtNs !== null) {
    widthMode = 'min_sensor_dt';
    blockWidthNs = minPositiveDtNs;
    widthLegend = `方块宽度 = min Δt = ${formatNsCompact(minPositiveDtNs)}（同机位相邻最小正间隔 · 可视化宽度，非曝光时长）`;
  } else if (!hasSensorsTable && timedBySensor.size === 0) {
    widthMode = 'unknown_sensors';
    widthLegend =
      spanNs !== null && spanNs > 0n
        ? '未提供 sensors.bin（机位未知），方块宽度为自适应可视宽度（非同机位间隔 / 非曝光时长）'
        : '未提供 sensors.bin 且仅单时刻，方块宽度仅作示意（未伪造时间跨度）';
  } else {
    widthMode = 'no_positive_interval';
    widthLegend = '所有已知机位均无相邻正时间间隔（单图或同刻重合），方块宽度仅作示意（非曝光时长）';
  }

  // Domain covers [minTimeNs, maxTimeNs + blockWidthNs] when blockWidthNs exists, else spanNs.
  const domainNs =
    spanNs === null
      ? null
      : blockWidthNs !== null
        ? spanNs + blockWidthNs
        : spanNs;

  const buildRow = (
    rowKey: string,
    sensorId: number | null,
    sensorName: string | null,
    isUnknown: boolean,
    list: Array<{ obs: ObservationEntry; timeNs: bigint }>,
    untimedCount: number,
  ): SpacetimeRow => {
    // Count coincident timestamps within this row so overlapping frames stack cleanly.
    const countsByTime = new Map<string, number>();
    for (const item of list) {
      const k = item.timeNs.toString();
      countsByTime.set(k, (countsByTime.get(k) ?? 0) + 1);
    }
    const seenByTime = new Map<string, number>();
    let maxLanes = 1;
    const blocks: SpacetimeBlock[] = list.map(item => {
      const k = item.timeNs.toString();
      const laneIndex = seenByTime.get(k) ?? 0;
      seenByTime.set(k, laneIndex + 1);
      const coincidentCount = countsByTime.get(k) ?? 1;
      if (coincidentCount > maxLanes) maxLanes = coincidentCount;

      const relNs = minTimeNs !== null ? item.timeNs - minTimeNs : 0n;
      const xFrac = domainNs !== null && domainNs > 0n ? bigIntFrac(relNs, domainNs) : 0;
      const widthFrac =
        blockWidthNs !== null && domainNs !== null && domainNs > 0n
          ? bigIntFrac(blockWidthNs, domainNs)
          : 0;

      return {
        obs: item.obs,
        timeNs: item.timeNs,
        relNs,
        xFrac,
        widthFrac,
        laneIndex,
        coincidentCount,
      };
    });

    return {
      rowKey,
      sensorId,
      sensorName,
      label: isUnknown ? '未知机位' : formatSensorLabel(sensorId, sensorName),
      isUnknown,
      timedCount: list.length,
      untimedCount,
      maxLanes,
      blocks,
    };
  };

  const rows: SpacetimeRow[] = [];
  for (const sid of Array.from(timedBySensor.keys()).sort((a, b) => a - b)) {
    const sname = sensorNameById.get(sid) ?? null;
    rows.push(
      buildRow(
        `sensor:${sid}`,
        sid,
        sname,
        false,
        timedBySensor.get(sid) ?? [],
        untimedCountBySensor.get(sid) ?? 0,
      ),
    );
  }
  if (unknownTimed.length > 0 || (unknownUntimedCount > 0 && rows.length === 0)) {
    rows.push(buildRow('unknown', null, null, true, unknownTimed, unknownUntimedCount));
  }

  return {
    clockDomain: meta.clock_domain ?? null,
    hasSensorsTable,
    totalObservations: rawObs.length,
    timedCount: timedItems.length,
    untimedObservations,
    minTimeNs,
    maxTimeNs,
    spanNs,
    domainNs,
    blockWidthNs,
    widthMode,
    widthLegend,
    rows,
  };
}
