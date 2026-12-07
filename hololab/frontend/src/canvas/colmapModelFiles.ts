import { resilientFetch } from "../net";

export type ColmapFileStem = "cameras" | "images" | "points3D";

export interface ColmapModelFile {
  name: `${ColmapFileStem}.${"txt" | "bin"}`;
  blob: Blob;
}

/** Try text first for existing previews. Only absence permits a fallback. */
export async function fetchColmapModelFile(
  baseUrl: string,
  stem: ColmapFileStem,
  optional: boolean,
  cache?: RequestCache,
): Promise<ColmapModelFile | null> {
  for (const extension of ["txt", "bin"] as const) {
    const name = `${stem}.${extension}` as const;
    const response = await resilientFetch(`${baseUrl}/${name}`, { cache });
    if (response.ok) return { name, blob: await response.blob() };
    if (response.status !== 404) throw new Error(`${name}: HTTP ${response.status}`);
  }
  if (optional) return null;
  throw new Error(`${stem}.txt and ${stem}.bin: HTTP 404`);
}

/** The binary camera header stores count, first ID/model, then width and height. */
export function firstBinaryCameraDims(buffer: ArrayBuffer): { width: number; height: number } | null {
  const view = new DataView(buffer);
  if (view.byteLength < 32 || view.getBigUint64(0, true) === 0n) return null;
  const width = Number(view.getBigUint64(16, true));
  const height = Number(view.getBigUint64(24, true));
  return Number.isSafeInteger(width) && Number.isSafeInteger(height) && width > 0 && height > 0
    ? { width, height }
    : null;
}

/** Read image names without decoding the pose or allocating the 2D observations. */
export function binaryImageNames(buffer: ArrayBuffer): string[] {
  const view = new DataView(buffer);
  const bytes = new Uint8Array(buffer);
  const decoder = new TextDecoder();
  const names: string[] = [];
  const poseBytes = 64; // image ID, quaternion, translation, camera ID
  const observationBytes = 24; // x, y, point3D ID
  let offset = 8;
  const count = view.getBigUint64(0, true);
  for (let i = 0n; i < count; i++) {
    const start = offset + poseBytes;
    const end = bytes.indexOf(0, start);
    if (end < 0 || end + 9 > bytes.length) throw new Error("Truncated images.bin record");
    names.push(decoder.decode(bytes.subarray(start, end)));
    const observations = view.getBigUint64(end + 1, true);
    offset = end + 9;
    if (observations > BigInt(Math.floor((bytes.length - offset) / observationBytes))) {
      throw new Error("Truncated images.bin observations");
    }
    offset += Number(observations) * observationBytes;
  }
  return names;
}
