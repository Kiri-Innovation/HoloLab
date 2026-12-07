import { describe, expect, it } from "vitest";
import { progressDuration } from "./NodeProgressLine";

describe("node progress time projection", () => {
  it("projects elapsed against a known zero baseline", () => {
    expect(progressDuration(20, 25, 100, { first: 0, firstAt: 0, last: 25, lastAt: 100 })).toBe(80);
    expect(progressDuration(20, 100, 100, null)).toBe(20);
  });

  it("waits for a timed advance when earlier steps could be carried over", () => {
    const first = { first: 50, firstAt: 1000, last: 50, lastAt: 1000 };
    expect(progressDuration(10, 50, 100, first)).toBeNull();
    expect(progressDuration(10, 55, 100, { ...first, last: 55, lastAt: 1100 })).toBeNull();
    expect(progressDuration(20, 60, 100, { ...first, last: 60, lastAt: 11000 })).toBe(60);
  });

  it("reports no estimate without elapsed time or completed work", () => {
    expect(progressDuration(null, 30, 100, null)).toBeNull();
    expect(progressDuration(20, 0, 100, null)).toBeNull();
  });
});
