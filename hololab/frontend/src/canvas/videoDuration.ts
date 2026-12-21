export const UNKNOWN_VIDEO_DURATION = "--:--.--";

/**
 * Format a media duration in seconds to 0.01s precision: ``M:SS.cc``
 * (or ``H:MM:SS.cc`` at or above one hour). Returns ``--:--.--`` when
 * the duration is unknown, non-finite, or non-positive.
 */
export function formatVideoDuration(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) {
    return UNKNOWN_VIDEO_DURATION;
  }
  const totalCentiseconds = Math.round(seconds * 100);
  const cs = totalCentiseconds % 100;
  const totalSeconds = Math.floor(totalCentiseconds / 100);
  const s = totalSeconds % 60;
  const m = Math.floor(totalSeconds / 60) % 60;
  const h = Math.floor(totalSeconds / 3600);
  const ss = `${s.toString().padStart(2, "0")}.${cs.toString().padStart(2, "0")}`;
  if (h > 0) return `${h}:${m.toString().padStart(2, "0")}:${ss}`;
  return `${m}:${ss}`;
}
