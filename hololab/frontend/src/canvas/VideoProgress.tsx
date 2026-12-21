import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent as ReactMouseEvent, type PointerEvent as ReactPointerEvent, type RefObject } from "react";
import { usePreviewIsParallel } from "./PreviewFullscreenContext";
import { formatVideoDuration } from "./videoDuration";
// The Viewer bus is optional in frontend builds for older hosts.
const busModules = import.meta.glob<{ useViewerBusFrame: (frame: RefObject<HTMLIFrameElement>) => () => void }>(
  "./ViewerBus.tsx", { eager: true },
);
const useBusFrame = busModules["./ViewerBus.tsx"]?.useViewerBusFrame ?? (() => undefined);

const message = "hololab-native-video-progress";
const interval = 50;

export function useVideoProgress(duration: number, seek: (seconds: number) => boolean | void) {
  const parallel = usePreviewIsParallel();
  const frame = useRef<HTMLIFrameElement>(null);
  const registerFrame = useBusFrame(frame);
  const latest = useRef({ duration, seek });
  latest.current = { duration, seek };
  const pending = useRef<number>();
  const drag = useRef<{ slider: HTMLInputElement; id: number; shared: boolean; progress?: number; sent?: number; sentAt: number }>();

  function applyPending() {
    const { duration, seek } = latest.current;
    if (pending.current !== undefined && duration > 0 && seek(pending.current * duration) !== false) pending.current = undefined;
  }
  useLayoutEffect(() => { applyPending(); });
  useEffect(() => {
    function receive(event: MessageEvent) {
      if (event.origin !== location.origin || event.source !== frame.current?.contentWindow || event.data?.type !== message) return;
      const { progress } = event.data;
      if (typeof progress !== "number" || !(progress >= 0 && progress <= 1) || drag.current) return;
      pending.current = progress;
      applyPending();
    }
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, []);

  function send(final: boolean) {
    const gesture = drag.current;
    if (!gesture?.shared || gesture.progress === undefined || gesture.progress === gesture.sent) return;
    const now = performance.now();
    if (final || now - gesture.sentAt >= interval) {
      frame.current?.contentWindow?.postMessage({ type: message, progress: gesture.progress }, location.origin);
      gesture.sentAt = now;
      gesture.sent = gesture.progress;
    }
  }
  function change(seconds: number, moved = false) {
    pending.current = undefined;
    if (moved && latest.current.duration > 0 && drag.current) {
      drag.current.progress = Math.min(1, Math.max(0, seconds / latest.current.duration));
      send(false);
    }
  }
  function finish() {
    send(true);
    const gesture = drag.current;
    drag.current = undefined;
    if (!gesture) return;
    sliderGestures.delete(gesture.slider);
    if (gesture.slider.hasPointerCapture(gesture.id)) gesture.slider.releasePointerCapture(gesture.id);
  }
  useEffect(() => {
    window.addEventListener("blur", finish);
    return () => window.removeEventListener("blur", finish);
  }, []);
  return {
    bridge: registerFrame && <iframe title="Video progress channel" ref={frame} onLoad={registerFrame} src="/video-progress-bridge.html" hidden />,
    change,
    finish,
    retry: applyPending,
    start(slider: HTMLInputElement, id: number, control: boolean) {
      drag.current = { slider, id, shared: parallel || control, sentAt: -Infinity };
    },
  };
}

export function NativeVideoControls({ video }: { video: RefObject<HTMLVideoElement> }) {
  const [, refresh] = useState(0);
  const parallel = usePreviewIsParallel();
  const [duration, setDuration] = useState(0);
  const [time, setTime] = useState(0);
  const pendingSeek = useRef<number>();
  function seek(seconds: number) {
    const element = video.current;
    if (!element || !Number.isFinite(element.duration) || !element.seekable.length) return false;
    element.currentTime = Math.min(seconds, element.duration);
    setTime(element.currentTime);
  }
  const progress = useVideoProgress(duration, seek);
  const element = video.current;
  useLayoutEffect(() => {
    const element = video.current;
    if (!element) {
      setDuration(0);
      setTime(0);
      return;
    }
    const sync = () => {
      setDuration(Number.isFinite(element.duration) && element.duration > 0 ? element.duration : 0);
      setTime(element.currentTime);
      if (pendingSeek.current !== undefined && seek(pendingSeek.current) !== false) pendingSeek.current = undefined;
      progress.retry();
    };
    const controls = () => refresh(value => value + 1);
    const timingEvents = ["loadedmetadata", "durationchange", "timeupdate", "progress", "canplay", "seeked", "emptied"];
    const controlEvents = ["play", "pause", "ended", "volumechange", "loadedmetadata", "emptied"];
    for (const event of timingEvents) element.addEventListener(event, sync);
    for (const event of controlEvents) element.addEventListener(event, controls);
    element.textTracks.addEventListener("change", controls);
    element.textTracks.addEventListener("addtrack", controls);
    sync();
    controls();
    return () => {
      for (const event of timingEvents) element.removeEventListener(event, sync);
      for (const event of controlEvents) element.removeEventListener(event, controls);
      element.textTracks.removeEventListener("change", controls);
      element.textTracks.removeEventListener("addtrack", controls);
    };
  }, [video]);
  const tracks = Array.from(element?.textTracks ?? []).filter(track => track.kind === "subtitles" || track.kind === "captions");
  function change(seconds: number, moved = false) {
    if (seek(seconds) === false) pendingSeek.current = seconds;
    else pendingSeek.current = undefined;
    progress.change(seconds, moved);
  }
  return <div className="hl-video-controls nodrag nopan nowheel"
    onPointerDown={event => event.stopPropagation()} onKeyDown={event => event.stopPropagation()}>
    {progress.bridge}
    <button type="button" onClick={() => {
      if (element?.paused) void element.play().catch(() => {});
      else element?.pause();
    }} aria-label={element?.paused === false ? "暂停" : "播放"}>{element?.paused === false ? "❚❚" : "▶"}</button>
    <input type="range" aria-label="播放进度" min={0} max={duration || 1} step="any" value={Math.min(time, duration)}
      disabled={!duration}
      {...videoSliderGesture({
        start: progress.start, finish: progress.finish, change,
      })}
      onChange={event => change(event.currentTarget.valueAsNumber)} />
    <span className="hl-video-duration" data-hl-video-duration="" aria-label="视频总时长">
      {formatVideoDuration(duration)}
    </span>
    <button type="button" aria-label={element?.muted ? "取消静音" : "静音"}
      onClick={() => { if (element) element.muted = !element.muted; }}>{element?.muted ? "🔇" : "🔊"}</button>
    <input type="range" aria-label="音量" min={0} max={1} step={0.05} value={element?.muted ? 0 : element?.volume ?? 1}
      onChange={event => { if (element) { element.volume = event.currentTarget.valueAsNumber; element.muted = false; } }} />
    {tracks.length > 0 && <select aria-label="字幕" value={String(tracks.findIndex(track => track.mode === "showing"))}
      onChange={event => tracks.forEach((track, i) => { track.mode = i === Number(event.currentTarget.value) ? "showing" : "disabled"; })}>
      <option value="-1">关闭字幕</option>
      {tracks.map((track, i) => <option key={i} value={i}>{track.label || track.language || i + 1}</option>)}
    </select>}
    {!parallel && <button type="button" aria-label="视频全屏" onClick={event => {
      if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
      else void event.currentTarget.closest(".hl-video-native")?.requestFullscreen?.().catch(() => {});
    }}>⛶</button>}
  </div>;
}

const sliderGestures = new WeakMap<HTMLInputElement, { id: number; value?: number }>();

export function videoSliderGesture({ start, finish, change }: {
  start: (slider: HTMLInputElement, id: number, control: boolean) => void;
  finish: () => void;
  change: (value: number, moved: boolean) => void;
}) {
  function move(event: ReactPointerEvent<HTMLInputElement>, moved: boolean) {
    const slider = event.currentTarget;
    const gesture = sliderGestures.get(slider);
    if (gesture?.id !== event.pointerId) return;
    const bounds = slider.getBoundingClientRect();
    const fraction = Math.max(0, Math.min(1, (event.clientX - bounds.left - 7) / Math.max(1, bounds.width - 14)));
    const value = fraction * Number(slider.max);
    if (gesture.value === value) return;
    gesture.value = value;
    change(value, moved);
  }
  function complete(event: ReactPointerEvent<HTMLInputElement>) {
    const slider = event.currentTarget;
    if (sliderGestures.get(slider)?.id !== event.pointerId) return;
    sliderGestures.delete(slider);
    finish();
  }
  return {
    onContextMenu: (event: ReactMouseEvent<HTMLInputElement>) => event.preventDefault(),
    onPointerDown(event: ReactPointerEvent<HTMLInputElement>) {
      if (event.button !== 0 || !event.isPrimary || event.currentTarget.disabled) return;
      event.preventDefault();
      event.stopPropagation();
      event.currentTarget.focus({ preventScroll: true });
      event.currentTarget.setPointerCapture(event.pointerId);
      sliderGestures.set(event.currentTarget, { id: event.pointerId });
      start(event.currentTarget, event.pointerId, event.ctrlKey);
      move(event, false);
    },
    onPointerMove(event: ReactPointerEvent<HTMLInputElement>) {
      if (event.currentTarget.hasPointerCapture(event.pointerId)) move(event, true);
    },
    onPointerUp: complete,
    onPointerCancel: complete,
    onLostPointerCapture: complete,
  };
}
