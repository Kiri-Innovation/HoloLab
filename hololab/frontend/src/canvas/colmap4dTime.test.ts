import {describe, expect, it} from 'vitest';
import {
  formatDurationNs,
  formatRelativeNs,
  formatSensorLabel,
  formatUtcIsoNs,
  parseExactNs,
} from './colmap4dTime';

describe('colmap4dTime exact int64 nanosecond & sensor labels', () => {
  it('preserves exact int64 nanosecond precision beyond Number.MAX_SAFE_INTEGER', () => {
    const t0 = parseExactNs('1796885594299494813', 1796885594299495000);
    const t1 = parseExactNs('1796885594299494899', 1796885594299495000);
    expect(t0).toBe(1796885594299494813n);
    expect(t1).toBe(1796885594299494899n);
    expect(t1! - t0!).toBe(86n);

    const t2 = parseExactNs('1796885594549337912', null);
    expect(formatRelativeNs(t2, t0)).toBe('+0.250s');
    expect(formatDurationNs(t0, t2)).toBe('0.250s');
    expect(formatRelativeNs(null, t0)).toBe('无时间戳');
  });

  it('formats epoch nanosecond timestamps deterministically in UTC across timezones', () => {
    const t = parseExactNs('1796885594299494813', null);
    // 1796885594s = 2026-12-10 06:53:14 UTC + 299494813 ns
    expect(formatUtcIsoNs(t)).toBe('2026-12-10 06:53:14.299494813 UTC');
    // Small relative/non-epoch timestamps return null instead of bogus 1970 dates
    expect(formatUtcIsoNs(500_000_000n)).toBeNull();
  });

  it('formats physical sensor labels handling sensor_id=0, duplicate aliases, unnamed, and unknown', () => {
    expect(formatSensorLabel(0, 'front')).toBe('#0 · front');
    expect(formatSensorLabel(7, 'front')).toBe('#7 · front');
    expect(formatSensorLabel(0, null)).toBe('#0 (未命名)');
    expect(formatSensorLabel(9, '')).toBe('#9 (未命名)');
    expect(formatSensorLabel(null, 'ignored')).toBe('未知机位');
    expect(formatSensorLabel(undefined, null)).toBe('未知机位');
  });
});
