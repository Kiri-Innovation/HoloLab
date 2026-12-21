import { createRef } from "react";
import { expect, it, describe } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { formatVideoDuration, UNKNOWN_VIDEO_DURATION } from "./videoDuration";
import { NativeVideoControls } from "./VideoProgress";

describe("formatVideoDuration", () => {
  it.each([
    [1.66562, "0:01.67"],
    [1.666667, "0:01.67"],
    [1.664999, "0:01.66"],
    [0.005, "0:00.01"],
    [0.004, "0:00.00"],
    [12.3, "0:12.30"],
    [59.996, "1:00.00"],
    [65.432, "1:05.43"],
    [3599.996, "1:00:00.00"],
    [3661.005, "1:01:01.01"],
  ])("formats %s seconds as %s", (seconds, expected) => {
    expect(formatVideoDuration(seconds)).toBe(expected);
  });

  it.each([0, -1, -0.01, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, undefined, null])(
    "returns unknown placeholder for %s",
    (value) => {
      expect(formatVideoDuration(value)).toBe(UNKNOWN_VIDEO_DURATION);
    },
  );
});

describe("NativeVideoControls duration label", () => {
  it("renders unknown duration placeholder before video metadata loads", () => {
    const html = renderToStaticMarkup(<NativeVideoControls video={createRef<HTMLVideoElement>()} />);
    expect(html).toContain('data-hl-video-duration=""');
    expect(html).toContain('aria-label="视频总时长"');
    expect(html).toContain(UNKNOWN_VIDEO_DURATION);
  });
});
