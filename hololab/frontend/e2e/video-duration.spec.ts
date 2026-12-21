import { test, expect, type Route } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

let dir: string;
let video1665620: Buffer;
let video342: Buffer;
let poster: Buffer;

function makeExactDurationMp4(outPath: string, targetSeconds: number) {
  const stepUs = Math.round(targetSeconds * 1_000_000) - 100_000;
  execFileSync("ffmpeg", [
    "-v", "error", "-y",
    "-f", "lavfi", "-i", "color=c=0x224466:s=160x90:r=10",
    "-frames:v", "2",
    "-vf", `settb=1/1000000,setpts=N*${stepUs}`,
    "-fps_mode", "passthrough",
    "-enc_time_base", "1/1000000",
    "-video_track_timescale", "1000000",
    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
    outPath,
  ]);
  const probed = Number(
    execFileSync("ffprobe", [
      "-v", "error",
      "-show_entries", "format=duration",
      "-of", "default=noprint_wrappers=1:nokey=1",
      outPath,
    ]).toString().trim(),
  );
  return probed;
}

function fulfillRangeMp4(route: Route, buf: Buffer) {
  const range = route.request().headers()["range"];
  const start = Number(range?.match(/bytes=(\d+)-/)?.[1] ?? 0);
  return route.fulfill({
    status: range ? 206 : 200,
    contentType: "video/mp4",
    headers: {
      "Accept-Ranges": "bytes",
      ...(range ? { "Content-Range": `bytes ${start}-${buf.length - 1}/${buf.length}` } : {}),
    },
    body: buf.subarray(start),
  });
}

test.beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "hololab-video-duration-"));
  const framePath = join(dir, "frame.png");
  execFileSync("ffmpeg", [
    "-v", "error", "-y",
    "-f", "lavfi", "-i", "color=c=0x224466:s=160x90:d=0.1",
    "-frames:v", "1",
    framePath,
  ]);
  poster = readFileSync(framePath);

  const p1 = join(dir, "vfr-1665620.mp4");
  const d1 = makeExactDurationMp4(p1, 1.66562);
  expect(d1).toBeCloseTo(1.66562, 5);
  video1665620 = readFileSync(p1);

  const p2 = join(dir, "clip-342.mp4");
  const d2 = makeExactDurationMp4(p2, 3.42);
  expect(d2).toBeCloseTo(3.42, 5);
  video342 = readFileSync(p2);
});

test.afterAll(() => {
  if (dir) rmSync(dir, { recursive: true, force: true });
});

test("displays 0.01s total duration, handles metadata loading, video switch reset, and unknown duration", async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 640 });

  let releaseSecondVideo!: () => void;
  const secondVideoGate = new Promise<void>((resolve) => {
    releaseSecondVideo = resolve;
  });

  await page.route("**/api/handles/*/summary", (route) => {
    const url = route.request().url();
    const size = url.includes("handle-clip-342")
      ? video342.length
      : url.includes("handle-unknown")
        ? 16
        : video1665620.length;
    return route.fulfill({
      json: {
        storage: "dir",
        fields: {
          entries: [{ name: "output.mp4", is_dir: false, size_bytes: size }],
        },
      },
    });
  });

  await page.route("**/proxy/fixture/**", async (route) => {
    const url = route.request().url();
    if (url.includes("/_thumb/")) {
      return route.fulfill({ contentType: "image/png", body: poster });
    }
    if (url.includes("clip342")) {
      await secondVideoGate;
      return fulfillRangeMp4(route, video342);
    }
    if (url.includes("unknown")) {
      // Invalid/corrupted media bytes => browser cannot resolve duration.
      return route.fulfill({ status: 200, contentType: "video/mp4", body: Buffer.from("not-a-valid-mp4") });
    }
    return fulfillRangeMp4(route, video1665620);
  });

  await page.goto("/e2e/fixtures/video-duration.html");

  const canvasHost = page.getByTestId("canvas-host");
  const singleHost = page.getByTestId("single-video-host");
  const gridDuration = canvasHost.locator("[data-hl-video-duration]");
  const singleDuration = singleHost.locator("[data-hl-video-duration]");

  // 1. Metadata loads for ~1.665620s video -> displays 0:01.67 in both video-grid and single video viewer.
  await expect(gridDuration).toHaveText("0:01.67", { timeout: 15_000 });
  await expect(singleDuration).toHaveText("0:01.67", { timeout: 15_000 });

  const mediaDuration = await canvasHost
    .locator("[data-hl-tile] video")
    .evaluate((v: HTMLVideoElement) => v.duration);
  expect(mediaDuration).toBeCloseTo(1.66562, 3);

  // Opening ZoomOverlay also preserves exact 0:01.67 display.
  await canvasHost.locator("[data-hl-tile]").click();
  await expect(canvasHost.locator("[data-hl-zoom-overlay]")).toBeVisible();
  await expect(gridDuration).toHaveText("0:01.67");
  await canvasHost.locator("[data-hl-zoom-back]").click();

  // 2. Switching to another video resets total duration to unknown placeholder before metadata loads.
  await page.locator('[data-switch="clip342"]').click();
  await expect(gridDuration).toHaveText("--:--.--");
  await expect(singleDuration).toHaveText("--:--.--");

  // Once metadata arrives, displays 0:03.42.
  releaseSecondVideo();
  await expect(gridDuration).toHaveText("0:03.42", { timeout: 15_000 });
  await expect(singleDuration).toHaveText("0:03.42", { timeout: 15_000 });

  // 3. Switching to a video with unknown/unreadable duration shows unknown placeholder (no stale 0:03.42).
  await page.locator('[data-switch="unknown"]').click();
  await expect(gridDuration).toHaveText("--:--.--");
  await expect(singleDuration).toHaveText("--:--.--");
});
