import { afterEach, describe, expect, it, vi } from "vitest";
import { binaryImageNames, fetchColmapModelFile, firstBinaryCameraDims } from "./colmapModelFiles";

afterEach(() => vi.unstubAllGlobals());

function mockResponses(...responses: Response[]) {
  const fetchMock = vi.fn();
  for (const response of responses) fetchMock.mockResolvedValueOnce(response);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("COLMAP model members", () => {
  it("keeps text precedence when the text member exists", async () => {
    const fetchMock = mockResponses(new Response("camera"));
    const file = await fetchColmapModelFile("/model", "cameras", false);
    expect(file?.name).toBe("cameras.txt");
    expect(await file?.blob.text()).toBe("camera");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("preserves the binary filename and bytes after a text 404", async () => {
    const fetchMock = mockResponses(
      new Response(null, { status: 404 }),
      new Response(new Uint8Array([0, 255])),
    );
    const file = await fetchColmapModelFile("/model", "points3D", true);
    expect(file?.name).toBe("points3D.bin");
    expect(new Uint8Array(await file!.blob.arrayBuffer())).toEqual(new Uint8Array([0, 255]));
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/model/points3D.txt", "/model/points3D.bin",
    ]);
  });

  it("distinguishes absent optional points from absent required members", async () => {
    mockResponses(...Array.from({ length: 4 }, () => new Response(null, { status: 404 })));
    await expect(fetchColmapModelFile("/model", "points3D", true)).resolves.toBeNull();
    await expect(fetchColmapModelFile("/model", "images", false)).rejects.toThrow(
      "images.txt and images.bin: HTTP 404",
    );
  });

  it("surfaces other HTTP errors even for optional points", async () => {
    const fetchMock = mockResponses(new Response(null, { status: 403 }));
    await expect(fetchColmapModelFile("/model", "points3D", true)).rejects.toThrow("HTTP 403");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("COLMAP binary thumbnail metadata", () => {
  it("reads the first camera dimensions and accepts an empty camera table", () => {
    const view = new DataView(new ArrayBuffer(32));
    expect(firstBinaryCameraDims(view.buffer)).toBeNull();
    view.setBigUint64(0, 2n, true);
    view.setBigUint64(16, 2688n, true);
    view.setBigUint64(24, 2016n, true);
    expect(firstBinaryCameraDims(view.buffer)).toEqual({ width: 2688, height: 2016 });
  });

  it("reads nested image names across nonempty and empty observation tables", () => {
    const names = ["cam 1/a.jpg", "cam+2/b.jpg"];
    const view = new DataView(new ArrayBuffer(8 + 2 * 73 + names.join("").length + 24));
    view.setBigUint64(0, 2n, true);
    let offset = 8;
    for (const [index, name] of names.entries()) {
      const start = offset + 64;
      const end = start + name.length;
      new Uint8Array(view.buffer).set(new TextEncoder().encode(name), start);
      view.setBigUint64(end + 1, index === 0 ? 1n : 0n, true);
      offset = end + 9 + (index === 0 ? 24 : 0);
    }
    expect(binaryImageNames(view.buffer)).toEqual(names);
    expect(() => binaryImageNames(view.buffer.slice(0, 8 + 73 + names[0].length))).toThrow(
      "Truncated images.bin observations",
    );
  });
});
