import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { tooltipGeometry } from "../ui/tooltipGeometry";

type Sample = { first: number; firstAt: number; last: number; lastAt: number };

export function progressDuration(elapsed: number | null, current: number, total: number, sample: Sample | null): number | null {
  if (elapsed == null || elapsed <= 0 || current === 0) return null;
  if (current === total) return elapsed;
  if (sample?.last !== current) return null;
  if (sample.first === 0) return elapsed * (total / current);
  const observed = (sample.lastAt - sample.firstAt) / 1000;
  const completed = current - sample.first;
  // A resumed job can report completed steps before this invocation began.
  // Estimate the remaining work using observed advances, not carried steps.
  return observed >= 1 && completed > 0
    ? elapsed + (total - current) * (observed / completed)
    : null;
}

export function NodeProgressLine({ current, total, startedAt, formatDuration }: {
  current: number;
  total: number;
  startedAt: number | null | undefined;
  formatDuration: (start: number, end: number) => string;
}) {
  const [pointer, setPointer] = useState<{ x: number; y: number } | null>(null);
  const [sample, setSample] = useState<Sample | null>(null);
  const [clock, setClock] = useState(0);
  const hovering = pointer !== null;
  const bubble = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const at = performance.now();
    setSample(previous => previous && current >= previous.last
      ? current === previous.last ? previous : { ...previous, last: current, lastAt: at }
      : { first: current, firstAt: at, last: current, lastAt: at });
  }, [current]);

  useEffect(() => {
    if (!hovering) return;
    const timer = window.setInterval(() => setClock(Date.now() / 1000), 1000);
    const dismiss = () => setPointer(null);
    window.addEventListener("blur", dismiss);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("blur", dismiss);
    };
  }, [hovering]);

  const elapsed = startedAt != null && Number.isFinite(startedAt) && startedAt > 0 && clock >= startedAt
    ? clock - startedAt : null;
  const expected = progressDuration(elapsed, current, total, sample);
  const progressText = `${current} / ${total}`;
  const timeText = `${elapsed == null ? "--" : formatDuration(0, elapsed)} / ${expected != null && Number.isFinite(expected) ? formatDuration(0, expected) : "--"}`;

  useLayoutEffect(() => {
    if (!pointer || !bubble.current) return;
    const element = bubble.current;
    const place = () => {
      const { left, top } = tooltipGeometry(
        { left: pointer.x, top: pointer.y, bottom: pointer.y, width: 0 },
        element.getBoundingClientRect(), { width: window.innerWidth, height: window.innerHeight }, 1,
      );
      element.style.left = `${left}px`;
      element.style.top = `${top}px`;
    };
    place();
    window.addEventListener("resize", place);
    return () => window.removeEventListener("resize", place);
  }, [pointer, progressText, timeText]);

  return (
    <>
      <div
        data-hl-progress-track=""
        style={{ position: "absolute", top: -4, left: 0, right: 0, height: 8 }}
        onPointerMove={event => {
          if (event.buttons || event.pointerType === "touch") { setPointer(null); return; }
          setClock(Date.now() / 1000);
          setPointer({ x: event.clientX, y: event.clientY });
        }}
        onPointerLeave={() => setPointer(null)}
        onPointerDown={() => setPointer(null)}
        onPointerCancel={() => setPointer(null)}
        onWheel={() => setPointer(null)}
      >
        <span
          role="progressbar"
          aria-label="运行进度"
          aria-valuemin={0}
          aria-valuemax={total}
          aria-valuenow={current}
          style={{
            position: "absolute",
            top: hovering ? 2.5 : 3,
            left: 0,
            width: `${100 * (current / total)}%`,
            height: hovering ? 2 : 1,
            background: "var(--status-running)",
            pointerEvents: "none",
          }}
        />
      </div>
      {hovering && createPortal(
        <div ref={bubble} role="tooltip" data-hl-progress-tooltip="" className="hl-tooltip" style={{
          color: "var(--status-running)", background: "var(--surface-2)", borderColor: "var(--border-strong)",
          fontSize: "var(--fs-sm)",
          fontVariantNumeric: "tabular-nums",
        }}>
          <div>已完成 / 总量 {progressText}</div>
          <div>已运行 / 预计总耗时 {timeText}</div>
        </div>,
        document.body,
      )}
    </>
  );
}
