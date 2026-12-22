/** Exact int64 nanosecond and timezone-independent UTC formatting + physical sensor labels. */

const NS_PER_SEC = 1_000_000_000n;
const NS_PER_MS = 1_000_000n;
// Unix epoch range ~2001-09-09 to ~2096-10-02 in nanoseconds
const EPOCH_MIN_NS = 1_000_000_000_000_000_000n;
const EPOCH_MAX_NS = 4_000_000_000_000_000_000n;

export function parseExactNs(
  rawStr?: string | null,
  fallbackNum?: number | null,
): bigint | null {
  if (typeof rawStr === 'string' && /^-?\d+$/.test(rawStr.trim())) {
    try {
      return BigInt(rawStr.trim());
    } catch {
      return null;
    }
  }
  if (typeof fallbackNum === 'number' && Number.isFinite(fallbackNum)) {
    return BigInt(Math.trunc(fallbackNum));
  }
  return null;
}

export function formatRelativeNs(
  timeNs: bigint | null,
  originNs: bigint | null,
): string {
  if (timeNs === null || originNs === null) return '无时间戳';
  const diff = timeNs - originNs;
  const sign = diff < 0n ? '-' : '+';
  const abs = diff < 0n ? -diff : diff;
  const roundedMs = (abs + NS_PER_MS / 2n) / NS_PER_MS;
  const secs = roundedMs / 1000n;
  const ms = roundedMs % 1000n;
  return `${sign}${secs.toString()}.${ms.toString().padStart(3, '0')}s`;
}

export function formatDurationNs(
  startNs: bigint | null,
  endNs: bigint | null,
): string | null {
  if (startNs === null || endNs === null) return null;
  const diff = endNs >= startNs ? endNs - startNs : startNs - endNs;
  const roundedMs = (diff + NS_PER_MS / 2n) / NS_PER_MS;
  const secs = roundedMs / 1000n;
  const ms = roundedMs % 1000n;
  return `${secs.toString()}.${ms.toString().padStart(3, '0')}s`;
}

/**
 * Format an epoch-scale int64 nanosecond timestamp strictly in UTC so display
 * never shifts across browser timezones and preserves all 9 nanosecond digits.
 */
export function formatUtcIsoNs(timeNs: bigint | null): string | null {
  if (timeNs === null || timeNs < EPOCH_MIN_NS || timeNs >= EPOCH_MAX_NS) {
    return null;
  }
  const sec = timeNs / NS_PER_SEC;
  const remNs = timeNs % NS_PER_SEC;
  const d = new Date(Number(sec) * 1000);
  if (!Number.isFinite(d.getTime())) return null;
  const isoSec = d.toISOString().slice(0, 19); // YYYY-MM-DDTHH:mm:ss (always UTC)
  return `${isoSec.replace('T', ' ')}.${remNs.toString().padStart(9, '0')} UTC`;
}

/**
 * Format physical sensor identity strictly by numeric ``sensor_id``.
 * - ``sensor_id === 0`` is a valid ID (never treated as missing/falsy).
 * - Duplicate aliases are always disambiguated by ``#sensor_id``.
 * - ``null`` / ``undefined`` renders honestly as unknown.
 */
export function formatSensorLabel(
  sensorId: number | null | undefined,
  sensorName?: string | null,
): string {
  if (sensorId === null || sensorId === undefined) return '未知机位';
  if (typeof sensorName === 'string' && sensorName.trim().length > 0) {
    return `#${sensorId} · ${sensorName}`;
  }
  return `#${sensorId} (未命名)`;
}
