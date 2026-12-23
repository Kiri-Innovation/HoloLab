import { expect, test, type Locator } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { gzipSync } from "node:zlib";
import { createHash } from "node:crypto";
import { join } from "node:path";

function ftgsFixture() {
  const fields = ["x", "y", "z", "f_dc_0", "f_dc_1", "f_dc_2", "opacity", "scale_0", "scale_1", "scale_2",
    "rot_0", "rot_1", "rot_2", "rot_3", "time", "log_duration", "velocity_0", "velocity_1", "velocity_2"];
  const header = Buffer.from(["ply", "format binary_little_endian 1.0", "comment ftgs_version 1", "comment time_units normalized",
    "comment sh_degree 0", "comment use_velocity 1", "comment min_duration 0.02", "comment opacity_floor 0.0001",
    "comment n_frames 10", "element vertex 2", ...fields.map(field => `property float ${field}`), "end_header", ""].join("\n"));
  const data = Buffer.alloc(2 * fields.length * 4);
  for (let row = 0; row < 2; row++) {
    const values = [row * .5, 0, 0, .7, -.2, .3, 2, -1, -1, -1, 1, 0, 0, 0, .5, -.5, row ? 1 : -1, 0, 0];
    values.forEach((value, index) => data.writeFloatLE(value, (row * fields.length + index) * 4));
  }
  return Buffer.concat([header, data]);
}

function splatvFixture() {
  const chunks = Buffer.from(JSON.stringify([{ type: "splat", size: 64, texwidth: 4, texheight: 1 }]));
  const header = Buffer.alloc(8), data = Buffer.alloc(64);
  header.writeUInt32LE(0x674b);
  header.writeUInt32LE(chunks.length, 4);
  data.writeUInt32LE(0x3c00, 12); // identity quaternion
  data.writeUInt32LE(0x38003800, 20); // two fp16 scales
  data.writeUInt32LE(0x3800, 24);
  data.writeUInt32LE(0xff60c0ff, 28);
  data.writeUInt32LE(0x3f33, 32); // linear X motion
  data.writeUInt32LE(0x38003800, 60); // center and duration
  return Buffer.concat([header, chunks, data]);
}

test.use({ viewport: { width: 1100, height: 1340 } });
test("Command mouse scrub links only opted-in timelines within its canvas", async ({ page }) => {
  const traffic: { type: string; progress: number; transport?: string }[] = [];
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.exposeFunction("recordTimeline", (data: typeof traffic[number]) => { traffic.push(data); });
  await page.addInitScript(() => {
    const viewLocations = new WeakSet<WebGLUniformLocation>();
    const timeLocations = new WeakSet<WebGLUniformLocation>();
    const gl = WebGL2RenderingContext.prototype;
    const getLocation = gl.getUniformLocation;
    const setMatrix = gl.uniformMatrix4fv;
    const setFloat = gl.uniform1f;
    gl.getUniformLocation = function (program, name) {
      const location = getLocation.call(this, program, name);
      if (location && name === "view") viewLocations.add(location);
      if (location && name === "time") timeLocations.add(location);
      return location;
    };
    gl.uniformMatrix4fv = function (location, transpose, value) {
      if (location && viewLocations.has(location) && this.canvas instanceof HTMLCanvasElement) {
        this.canvas.dataset.testViewMatrix = JSON.stringify(Array.from(value));
      }
      setMatrix.call(this, location, transpose, value);
    };
    gl.uniform1f = function (location, value) {
      if (location && timeLocations.has(location) && this.canvas instanceof HTMLCanvasElement) {
        this.canvas.dataset.testRenderTime = String(value);
      }
      setFloat.call(this, location, value);
    };
    if (window === parent) {
      localStorage.setItem("colmaputil.splatv.helpers", "off");
      localStorage.setItem("colmaputil.default_view", '{"v":2,"orbitTarget":[0,0,0],"orbitRadius":4,"yaw":0,"pitch":0,"fov":60}');
      localStorage.setItem("colmaputil.ftgsply.playback", '{"mode":"manual","time":0.2,"direction":1}');
      localStorage.setItem("colmaputil.splatv.playback", '{"mode":"auto","time":0.3,"direction":-1}');
    }
    addEventListener("message", event => {
      const record = (window as unknown as { recordTimeline: (data: unknown) => Promise<void> }).recordTimeline;
      if (["hololab-timeline-scrub", "hololab-timeline-seek"].includes(event.data?.type)) {
        void record(event.data);
      } else if (event.data?.type === "hololab-viewer-bus" && event.data.topic === "hololab:timeline/scrub") {
        const type = { publish: "hololab-timeline-scrub", event: "hololab-timeline-seek" }[event.data.op as "publish" | "event"];
        if (type) void record({ type, progress: JSON.parse(event.data.json), transport: "bus" });
      }
    });
  });
  const pi4Assets = process.env.VIEWER_TIMELINE_PI4_ASSETS;
  const stgPack = process.env.VIEWER_TIMELINE_STG_PACK;
  const oldViewer = process.env.VIEWER_TIMELINE_LEGACY_HTML;
  if (oldViewer) await page.route(url => url.pathname === "/colmaputil/index.html" &&
    url.searchParams.get("embed") === "splatv", async route => route.fulfill({
      contentType: "text/html", body: await readFile(oldViewer),
    }));
  if (stgPack) await page.route("**/timeline-fixture/stg/*", async route => {
    const file = new URL(route.request().url()).pathname.split("/").at(-1);
    if (!file || !["index.html", "viewer.js"].includes(file)) return route.abort();
    const body = await readFile(join(stgPack, "viewers/splatv", file));
    return route.fulfill({ body, contentType: file.endsWith(".js") ? "text/javascript" : "text/html" });
  });
  if (pi4Assets) {
    await page.route("**/timeline-fixture/pi4/*", async route => {
      const file = new URL(route.request().url()).pathname.split("/").at(-1);
      if (!file || !["index.html", "preview.css", "preview.js", "orbit-control.js"].includes(file)) return route.abort();
      const contentType = file.endsWith(".js") ? "text/javascript" : file.endsWith(".css") ? "text/css" : "text/html";
      const body = await readFile(join(pi4Assets, file));
      return route.fulfill({ body, contentType });
    });
    const arrays: Record<string, { dtype: string; shape: number[]; offset: number; bytes: number }> = {};
    const buffers: Buffer[] = [];
    let bytes = 0;
    const frames = 11;
    function array(name: string, dtype: string, shape: number[], values: Float32Array | Float64Array | Uint32Array | Uint8Array) {
      const buffer = Buffer.from(values.buffer, values.byteOffset, values.byteLength);
      arrays[name] = { dtype, shape, offset: bytes, bytes: buffer.length };
      buffers.push(buffer);
      bytes += buffer.length;
    }
    array("frame_offsets", "<u4", [frames + 1], new Uint32Array(frames + 1));
    array("timestamps", "<f8", [frames], Float64Array.from({ length: frames }, (_, i) => i * 2));
    array("xyz", "<f4", [1, 3], new Float32Array([0, 0, 0]));
    array("rgb", "|u1", [1, 3], new Uint8Array([240, 110, 30]));
    array("frame_xyz", "<f4", [0, 3], new Float32Array());
    array("frame_rgb", "|u1", [0, 3], new Uint8Array());
    array("camera_centers", "<f4", [frames, 3], new Float32Array(frames * 3));
    const frustum = [0, 0, 0, -1, -1, 1, 1, -1, 1, 1, 1, 1, -1, 1, 1];
    array("camera_frustums", "<f4", [frames, 5, 3], new Float32Array(Array.from({ length: frames }, () => frustum).flat()));
    array("segments", "<u4", [frames], new Uint32Array(frames));
    await page.route("**/proxy/test/pi4/scene.json", route => route.fulfill({ json: {
      format: "pi4_web_scene_v1", frames, points: 1, duration: 22, bounds: { min: [-1, -1, -1], max: [1, 1, 1] },
      data: { compression: "gzip", file: "scene.bin.gz", bytes, arrays },
    } }));
    await page.route("**/proxy/test/pi4/scene.bin.gz", route => route.fulfill({
      body: gzipSync(Buffer.concat(buffers)), contentType: "application/octet-stream",
    }));
  }
  const metric = { net: [{ W: [[0]], b: [0] }], log_m: 0, tril_i: [0], tril_j: [0], diag: [true], eps: .1 };
  await page.route("**/timeline-fixture/lag/viewer_data/gaussians.js", route => route.fulfill({
    contentType: "text/javascript",
    body: `window.PEND_DATA = ${JSON.stringify({
      latent_dim: 1, initial_u: [0], initial_v: [.02],
      gaussians: [{ p: [0, 0], mz: 0, jac: [.2, 0], szzi: 1, scinv: [25, 0, 25], a: 1, c: [1, .6, .3] }],
    })};`,
  }));
  await page.route("**/timeline-fixture/lag/viewer_data/lnn_meta.js", route => route.fulfill({
    contentType: "text/javascript",
    body: `window.X_LNN = ${JSON.stringify({
      d: 1, fps: 5, dt_frames: 1, ridge: .01, metric, rayleigh: metric,
      whiten: { mean: [0], W_inv: [[1]] },
      energy: { diffeo: [], icnn: [{ Wz: [[0]], b: [0] }], w_out: [0], eps_strong: .1, g_rest: 0, u_rest: [0], grad_rest: [0] },
    })};`,
  }));
  await page.route("**/timeline-fixture/tiny.ftgs.ply", route => route.fulfill({ body: ftgsFixture(), contentType: "application/octet-stream" }));
  await page.route("**/timeline-fixture/tiny.splatv", route => route.fulfill({ body: splatvFixture(), contentType: "application/octet-stream" }));
  await page.route("**/timeline-fixture/legacy.html", route => route.fulfill({
    contentType: "text/html", body: '<input type="range" value="20"><script>addEventListener("message", e => { if (e.data.type === "hololab-timeline-seek") document.querySelector("input").value = 100 * e.data.progress; });</script>',
  }));
  await page.route("**/proxy/test/_format/colmap4d/**", route => {
    const seconds = route.request().url().includes("/long?") ? 14 : 2;
    const files = {
      "cameras.txt": "1 PINHOLE 320 240 300 300 160 120\n",
      "images.txt": "1 1 0 0 0 0 0 0 1 first.png\n1 2 -1\n2 1 0 0 0 1 0 0 1 last.png\n1 2 -1\n",
      "times.txt": `1 1000000000\n2 ${(seconds + 1) * 1e9}\n`,
      "points3D.txt": "# empty points\n",
    };
    return route.fulfill({ json: { format: "colmap4d", part: "cameras", result: {
      files: Object.entries(files).map(([name, content]) => ({ name, base64: Buffer.from(content).toString("base64") })),
      total: 0, shown: 0, image_names: ["first.png", "last.png"], estimated: false, camera_bounds: null, next_offset: null,
    } } });
  });
  const query = new URLSearchParams();
  if (pi4Assets) query.set("pi4", "1");
  if (stgPack) query.set("stg", "1");
  await page.goto(`/e2e/fixtures/viewer-timeline.html?${query}`);
  const ftgs = page.frameLocator('iframe[title="FTGS"]');
  const splatvHost = page.frameLocator('iframe[title="SplaTV"]');
  const splatv = stgPack ? splatvHost.frameLocator("iframe") : splatvHost;
  const pi4 = page.frameLocator('iframe[title="Pi4"]');
  const lag = page.frameLocator('iframe[title="LaGSplat Viewer"]');
  const lagSlider = lag.locator("#t");
  const legacy = page.frameLocator('iframe[title="Legacy"]').locator("input");
  const colmap = (name: string) => page.getByRole("region", { name }).frameLocator("iframe");
  const range = (name: string) => colmap(name).locator('input[type="range"]').first();
  const short = range("short"), long = range("long"), isolated = range("isolated");
  const thumb = ftgs.getByRole("slider"), other = splatv.getByRole("slider");
  await expect(ftgs.getByText("首帧已就绪", { exact: true })).toBeVisible();
  await expect(splatv.locator("canvas")).toHaveAttribute("data-test-view-matrix", /.+/);
  await expect(colmap("long").getByText(/\/ 14\.000 s/)).toBeVisible();
  await expect(colmap("short").getByText(/\/ 2\.000 s/)).toBeVisible();
  const isolatedBefore = await isolated.inputValue();
  const recipientCanvas = splatv.locator("canvas");
  await expect(recipientCanvas).toHaveAttribute("data-test-view-matrix", /.+/);
  const viewBefore = await recipientCanvas.getAttribute("data-test-view-matrix");

  const pixels: Record<string, string> = {};
  async function capturePixels(canvas: Locator, name: string) {
    const bytes = await canvas.screenshot({
      path: test.info().outputPath(`${name}.png`),
      style: ".splatv-hud,.splatv-time-control,.splatv-build,.splatv-helpers,.splatv-stats {visibility:hidden!important}",
    });
    return pixels[name] = createHash("sha256").update(bytes).digest("hex");
  }
  async function expectRendered(canvas: Locator, progress: number) {
    await expect.poll(async () => {
      const value = await canvas.getAttribute("data-test-render-time");
      return value === null ? Infinity : Math.abs(Number(value) - progress);
    }).toBeLessThan(.007);
  }
  const ftgsCanvas = ftgs.locator("canvas");
  const legacyRenderer = Boolean(oldViewer);
  const initialPixels = !legacyRenderer ? await capturePixels(recipientCanvas, "splatv-initial") : undefined;

  async function position(track: Locator, fraction: number) {
    const box = (await track.boundingBox())!;
    await page.mouse.move(box.x + box.width * fraction, box.y + box.height / 2, { steps: 5 });
  }
  async function matched(source: Locator, target: Locator, approximate: number) {
    const value = source === thumb ? Number(await thumb.getAttribute("aria-valuenow")) : Number(await source.inputValue());
    expect(Math.abs(value - approximate)).toBeLessThan(.06);
    await expect.poll(async () => Math.abs(Number(await target.inputValue()) - value)).toBeLessThan(.006);
    return value;
  }
  const pi4Slider = pi4.locator("#timeline");
  if (pi4Assets) {
    await expect(pi4Slider).toBeEnabled();
    const pi4Play = pi4.getByRole("button", { name: "Play", exact: true });
    const pi4PlayBox = (await pi4Play.boundingBox())!;
    await page.mouse.click(pi4PlayBox.x + pi4PlayBox.width / 2, pi4PlayBox.y + pi4PlayBox.height / 2);
    await pi4Play.click();
    await expect(pi4.getByRole("button", { name: "Pause", exact: true })).toBeVisible();
  }

  await expect(lag.getByText(/OURS: LNN ROLLOUT/)).toBeVisible();
  const lagPause = lag.getByRole("button", { name: "Pause", exact: true });
  const lagPauseBox = (await lagPause.boundingBox())!;
  await page.mouse.click(lagPauseBox.x + lagPauseBox.width / 2, lagPauseBox.y + lagPauseBox.height / 2);
  await lagPause.click();
  await expect(lag.getByRole("button", { name: "Play", exact: true })).toBeVisible();

  const track = ftgs.locator(".splatv-time-track");
  await position(track, .2);
  await page.mouse.click((await track.boundingBox())!.x + 30, (await track.boundingBox())!.y + 4); // existing activation shield
  const shortBefore = await short.inputValue();
  const trackBox = (await track.boundingBox())!;
  await page.keyboard.down("Meta");
  await page.mouse.click(trackBox.x + trackBox.width * .24, trackBox.y + trackBox.height / 2);
  await page.keyboard.up("Meta");
  await expect(short).toHaveValue(shortBefore);
  await position(track, .23);
  await page.mouse.down();
  await position(track, .39);
  await expect(short).toHaveValue(shortBefore);
  await page.keyboard.down("Meta");
  await position(track, .56);
  const first = await matched(thumb, short, .56);
  await matched(thumb, long, .56);
  await expect.poll(async () => Math.abs(Number(await lagSlider.inputValue()) / 1000 - first)).toBeLessThan(.006);
  await expect(lag.getByRole("button", { name: "Play", exact: true })).toBeVisible();
  if (pi4Assets) {
    await expect(pi4Slider).toHaveValue(String(1 + Math.round(first * 10)));
    await expect(pi4.getByRole("button", { name: "Pause", exact: true })).toBeVisible();
  }
  await expect(other).toHaveAttribute("data-mode", "auto");
  await expect.poll(async () => Math.abs(Number(await other.getAttribute("aria-valuenow")) - first)).toBeLessThan(.006);
  let firstPixels: string | undefined;
  if (!legacyRenderer) {
    await expectRendered(recipientCanvas, first);
    firstPixels = await capturePixels(recipientCanvas, "splatv-first-seek");
    expect(firstPixels).not.toBe(initialPixels);
  }
  await position(track, .71);
  const secondSeek = await matched(thumb, short, .71);
  if (!legacyRenderer) {
    await expectRendered(recipientCanvas, secondSeek);
    expect(await capturePixels(recipientCanvas, "splatv-second-seek")).not.toBe(firstPixels);
  }
  await expect(recipientCanvas).toHaveAttribute("data-test-view-matrix", viewBefore!);
  await page.screenshot({ path: test.info().outputPath("viewer-timeline-linked.png") });
  await page.keyboard.up("Meta");
  const lastLinked = await short.inputValue();
  await position(track, .86);
  await page.mouse.up();
  await expect(short).toHaveValue(lastLinked);
  await expect(thumb).toHaveAttribute("data-mode", "manual");

  // The focused track already handles wheel input. Meta opts that existing seek into the bus.
  const zoomBefore = await page.evaluate(() => visualViewport!.scale);
  const sourceBeforeWheel = await thumb.getAttribute("aria-valuenow");
  await position(track, .5);
  await page.mouse.wheel(0, 500);
  await expect(thumb).not.toHaveAttribute("aria-valuenow", sourceBeforeWheel!);
  await expect(short).toHaveValue(lastLinked);
  await page.keyboard.down("Meta");
  const canvasBox = (await ftgsCanvas.boundingBox())!;
  await page.mouse.move(canvasBox.x + canvasBox.width / 2, canvasBox.y + canvasBox.height / 2);
  await page.mouse.wheel(0, 400);
  await expect(short).toHaveValue(lastLinked);
  await position(track, .5);
  const wheelStart = Number(await thumb.getAttribute("aria-valuenow"));
  await page.mouse.wheel(0, 1000);
  await expect.poll(async () => Math.abs(Number(await thumb.getAttribute("aria-valuenow")) - (wheelStart - .2))).toBeLessThan(.005);
  const wheelProgress = Number(await thumb.getAttribute("aria-valuenow"));
  await matched(thumb, short, wheelProgress);
  await matched(thumb, long, wheelProgress);
  await expect(isolated).toHaveValue(isolatedBefore);
  if (!legacyRenderer) {
    await expectRendered(recipientCanvas, wheelProgress);
    expect(await capturePixels(recipientCanvas, "splatv-wheel")).not.toBe(pixels["splatv-second-seek"]);
  }
  await page.mouse.wheel(0, 10000);
  await expect(short).toHaveValue("0");
  await expect(long).toHaveValue("0");
  await expect(thumb).toHaveAttribute("aria-valuenow", "0.000");
  const atBoundary = traffic.length;
  await page.mouse.wheel(0, 600);
  await page.keyboard.up("Meta");
  await page.waitForTimeout(150);
  expect(traffic).toHaveLength(atBoundary);
  expect(await page.evaluate(() => visualViewport!.scale)).toBe(zoomBefore);

  const shortBox = (await short.boundingBox())!;
  await page.mouse.click(shortBox.x + 5, shortBox.y + shortBox.height / 2); // activate this viewer
  await page.keyboard.down("Meta");
  await position(short, .65);
  await page.mouse.down();
  await position(short, .35);
  const reverse = await matched(short, long, .35);
  await expect.poll(async () => Math.abs(Number(await thumb.getAttribute("aria-valuenow")) - reverse)).toBeLessThan(.006);
  await expectRendered(ftgsCanvas, reverse);
  const reversePixels = await capturePixels(ftgsCanvas, "ftgs-first-seek");
  await position(short, -.35); // drag leaves its iframe, across another viewer
  await page.mouse.up();
  await page.keyboard.up("Meta");
  await expect(short).toHaveValue("0");
  await expect(long).toHaveValue("0");
  await expect(thumb).toHaveAttribute("aria-valuenow", "0.000");
  await expectRendered(ftgsCanvas, 0);
  expect(await capturePixels(ftgsCanvas, "ftgs-endpoint")).not.toBe(reversePixels);
  await expect(isolated).toHaveValue(isolatedBefore);
  await expect(legacy).toHaveValue("20");
  const count = traffic.length;
  await page.waitForTimeout(200);
  expect(traffic).toHaveLength(count);
  expect(traffic.filter(data => data.type === "hololab-timeline-seek")).toHaveLength(
    (4 + Number(Boolean(pi4Assets)) + Number(Boolean(stgPack))) * traffic.filter(data => data.type === "hololab-timeline-scrub").length,
  );
  if (stgPack || oldViewer) {
    const wrappedTrack = splatv.locator(".splatv-time-track");
    const bounds = (await wrappedTrack.boundingBox())!;
    await page.mouse.click(bounds.x + bounds.width / 2, bounds.y + 4);
    await page.keyboard.down("Meta");
    await position(wrappedTrack, .4);
    await page.mouse.down();
    await position(wrappedTrack, 1.2);
    await page.mouse.up();
    await page.keyboard.up("Meta");
    await expect(other).toHaveAttribute("aria-valuenow", "1.000");
    await expect(short).toHaveValue("1");
    await expect(long).toHaveValue("1");
    await expect(lagSlider).toHaveValue("1000");
    await expect(thumb).toHaveAttribute("aria-valuenow", "1.000");
    await expectRendered(ftgsCanvas, 1);
    expect(await capturePixels(ftgsCanvas, "ftgs-nested-or-legacy-seek")).not.toBe(pixels["ftgs-endpoint"]);
    await expect(isolated).toHaveValue(isolatedBefore);
    await expect(legacy).toHaveValue("20");
  }
  if (oldViewer && !stgPack) {
    const scrub = traffic.filter(event => event.type === "hololab-timeline-scrub");
    expect(scrub.some(event => event.transport === "bus")).toBe(true);
    expect(scrub.some(event => event.transport === undefined)).toBe(true);
    expect(traffic.filter(event => event.type === "hololab-timeline-seek"))
      .toHaveLength((4 + Number(Boolean(pi4Assets))) * scrub.length);
    const settled = traffic.length;
    await page.waitForTimeout(150);
    expect(traffic).toHaveLength(settled);
  }
  const outsideTraffic = traffic.length;
  await page.evaluate(() => {
    const spacer = document.createElement("div");
    spacer.style.height = "120vh";
    document.body.append(spacer);
    window.scrollTo(0, 0);
  });
  await page.mouse.move(1093, 700); // page margin, outside all iframe controls
  await page.mouse.wheel(0, 160);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(0);
  expect(traffic).toHaveLength(outsideTraffic);
  await page.evaluate(() => window.scrollTo(0, 0));
  expect(errors).toEqual([]);
  await test.info().attach("canvas-pixel-hashes", { body: JSON.stringify(pixels, null, 2), contentType: "application/json" });
  await test.info().attach("timeline-messages", { body: JSON.stringify(traffic, null, 2), contentType: "application/json" });
  await page.screenshot({ path: test.info().outputPath("viewer-timeline.png") });
});
