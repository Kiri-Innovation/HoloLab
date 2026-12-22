import { describe, expect, it } from 'vitest';
import type { Colmap4dTimeMeta } from './colmap4dPayload';
import { buildSpacetimeGrid } from './colmap4dSpacetime';

describe('colmap4dSpacetime grid layout engine', () => {
  it('groups strictly by physical sensor_id (never camera_id), preserves sensor_id=0 and duplicate aliases, and uses global min positive same-sensor dt', () => {
    const meta: Colmap4dTimeMeta = {
      format: 'colmap4d.v2',
      clock_domain: 'rig_clock',
      has_sensors_table: true,
      sensors_count: 3,
      cameras_count: 6, // 6 per-frame intrinsics MUST NOT create 6 rows!
      sensors: [
        { sensor_id: 0, name: 'front', image_count: 3 },
        { sensor_id: 7, name: 'front', image_count: 2 }, // duplicate alias
        { sensor_id: 9, name: null, image_count: 0 }, // unnamed empty sensor
      ],
      observations: [
        // Sensor 0: dt = 33_333_333 ns (and a coincident duplicate at t0!)
        { id: 1, camera_id: 101, sensor_id: 0, sensor_name: 'front', name: 's0_a.jpg', has_pose: false, time_ns: 1796885594299494813, time_ns_str: '1796885594299494813' },
        { id: 2, camera_id: 102, sensor_id: 0, sensor_name: 'front', name: 's0_a_dup.jpg', has_pose: false, time_ns: 1796885594299494813, time_ns_str: '1796885594299494813' },
        { id: 3, camera_id: 103, sensor_id: 0, sensor_name: 'front', name: 's0_b.jpg', has_pose: false, time_ns: 1796885594332828146, time_ns_str: '1796885594332828146' },
        // Sensor 7: dt = 20_000_000 ns (smaller -> global min positive dt!)
        { id: 4, camera_id: 104, sensor_id: 7, sensor_name: 'front', name: 's7_a.jpg', has_pose: false, time_ns: 1796885594310000000, time_ns_str: '1796885594310000000' },
        { id: 5, camera_id: 105, sensor_id: 7, sensor_name: 'front', name: 's7_b.jpg', has_pose: false, time_ns: 1796885594330000000, time_ns_str: '1796885594330000000' },
        // Unknown sensor + untimed observation
        { id: 6, camera_id: 106, sensor_id: null, sensor_name: null, name: 'unk_timed.jpg', has_pose: false, time_ns: 1796885594320000000, time_ns_str: '1796885594320000000' },
        { id: 7, camera_id: 106, sensor_id: 0, sensor_name: 'front', name: 's0_untimed.jpg', has_pose: false, time_ns: null, time_ns_str: null },
      ],
    };

    const grid = buildSpacetimeGrid(meta);
    expect(grid.clockDomain).toBe('rig_clock');
    expect(grid.timedCount).toBe(6);
    expect(grid.untimedObservations.map(o => o.id)).toEqual([7]);
    expect(grid.minTimeNs).toBe(1796885594299494813n);
    expect(grid.maxTimeNs).toBe(1796885594332828146n);
    // Global minimum strictly positive interval across known sensors = 20ms (from sensor 7, ignoring dt=0 coincidence in sensor 0!)
    expect(grid.widthMode).toBe('min_sensor_dt');
    expect(grid.blockWidthNs).toBe(20_000_000n);
    expect(grid.widthLegend).toContain('20.000 ms');
    expect(grid.widthLegend).toContain('非曝光时长');

    // 4 rows: sensor 0, sensor 7, sensor 9, unknown (NEVER 6 rows for 6 camera_ids!)
    expect(grid.rows.map(r => r.rowKey)).toEqual(['sensor:0', 'sensor:7', 'sensor:9', 'unknown']);
    expect(grid.rows[0].label).toBe('#0 · front');
    expect(grid.rows[1].label).toBe('#7 · front');
    expect(grid.rows[2].label).toBe('#9 (未命名)');
    expect(grid.rows[3].label).toBe('未知机位');

    // Coincident frames at t0 on sensor 0 stack cleanly into 2 sub-lanes
    expect(grid.rows[0].maxLanes).toBe(2);
    expect(grid.rows[0].blocks[0].laneIndex).toBe(0);
    expect(grid.rows[0].blocks[0].coincidentCount).toBe(2);
    expect(grid.rows[0].blocks[1].laneIndex).toBe(1);
    expect(grid.rows[0].blocks[1].coincidentCount).toBe(2);
    expect(grid.rows[0].blocks[0].xFrac).toBe(0);
  });

  it('handles 4-table v2 / legacy v1 (no sensors table) and single-timestamp models honestly without fabricating intervals', () => {
    const singleMeta: Colmap4dTimeMeta = {
      format: 'colmap4d.v2',
      clock_domain: null,
      has_sensors_table: true,
      sensors: [{ sensor_id: 0, name: 'solo', image_count: 1 }],
      observations: [
        { id: 1, camera_id: 1, sensor_id: 0, sensor_name: 'solo', name: 'only.jpg', has_pose: true, time_ns: 500, time_ns_str: '500' },
      ],
    };
    const g1 = buildSpacetimeGrid(singleMeta);
    expect(g1.widthMode).toBe('no_positive_interval');
    expect(g1.blockWidthNs).toBeNull();
    expect(g1.spanNs).toBe(0n);

    const legacyMeta: Colmap4dTimeMeta = {
      format: 'colmap4d.v1_legacy',
      clock_domain: 'legacy_clk',
      has_sensors_table: false,
      cameras_count: 50,
      observations: [
        { id: 1, camera_id: 1, sensor_id: null, sensor_name: null, name: 'a.jpg', has_pose: true, time_ns: 1000, time_ns_str: '1000' },
        { id: 2, camera_id: 2, sensor_id: null, sensor_name: null, name: 'b.jpg', has_pose: true, time_ns: 2000, time_ns_str: '2000' },
      ],
    };
    const g2 = buildSpacetimeGrid(legacyMeta);
    expect(g2.widthMode).toBe('unknown_sensors');
    expect(g2.rows).toHaveLength(1);
    expect(g2.rows[0].rowKey).toBe('unknown');
    expect(g2.rows[0].timedCount).toBe(2);
  });
});
