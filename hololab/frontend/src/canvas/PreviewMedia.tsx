import "./previewSourceLoading.css";
import { useLayoutEffect, useRef, useState, type VideoHTMLAttributes } from "react";
import { NativeVideoControls } from "./VideoProgress";
import { MediaResolution } from "./MediaResolution";
import { usePreviewIsFullscreen } from "./PreviewFullscreenContext";

/** Keep the node, file path, and authorization parameters of the proxy URL. */
export function mediaVariant(source: string, route: "_thumb" | "_preview", size: string, query: string) {
  const url = new URL(source, location.href);
  if (url.origin !== location.origin) return source;
  const match = /^(\/proxy\/[^/]+)\/(.+)$/.exec(url.pathname);
  if (!match) return source;
  for (const [name, value] of new URLSearchParams(query)) url.searchParams.set(name, value);
  return `${match[1]}/${route}/${size}/${match[2]}${url.search}`;
}

export function SourceLoading({ kind }: { kind: "image" | "video" }) {
  const label = kind === "image" ? "正在加载原图" : "正在加载原视频";
  return <span className="hl-preview-source-loading">
    <span>
      <span role="status">{label}</span>
      <progress aria-label={label} />
    </span>
  </span>;
}

export function SourceUnavailable({ retry }: { retry?: () => void }) {
  return <span className="hl-preview-source-status">
    <span role="status">原文件无法播放或显示，正在使用预览版本</span>
    {retry && <button className="nodrag nopan hl-button--ghost" type="button" onClick={event => {
      event.stopPropagation();
      retry();
    }}>重试</button>}
  </span>;
}

type VideoProps = VideoHTMLAttributes<HTMLVideoElement> & {
  source: string;
  preview: string;
  showResolution?: boolean;
  activeRef?: (video: HTMLVideoElement | null) => void;
};

function trackKey(track: TextTrack) {
  return JSON.stringify([track.kind, track.language, track.label]);
}

function transferSettings(from: HTMLVideoElement, to: HTMLVideoElement) {
  to.volume = from.volume;
  to.muted = from.muted;
  to.playbackRate = from.playbackRate;
  to.defaultPlaybackRate = from.defaultPlaybackRate;
  for (const [index, track] of Array.from(from.textTracks).entries()) {
    const target = Array.from(to.textTracks).find(candidate =>
      candidate.kind === track.kind && candidate.language === track.language && candidate.label === track.label)
      ?? to.textTracks[index];
    if (target) target.mode = track.mode;
  }
}

function mediaTime(time: number, video: HTMLVideoElement) {
  // Generated previews resample the entire stream from its start. Map
  // elapsed seconds 1:1 and clamp only the trailing encoder-rounding gap.
  if (!Number.isFinite(video.duration)) return time;
  return Math.min(time, video.duration);
}

export function PreviewQualityVideo(props: VideoProps) {
  return <QualityVideo key={JSON.stringify([props.source, props.preview])} {...props} />;
}

function QualityVideo({ source, preview, activeRef, showResolution, style, controls, ...props }: VideoProps) {
  const fullscreen = usePreviewIsFullscreen();
  const wantsSource = fullscreen && source !== preview;
  const [sourceVisible, setSourceVisible] = useState(false);
  const [previewFailed, setPreviewFailed] = useState(false);
  const [failed, setFailed] = useState(false);
  const [size, setSize] = useState<{ width: number; height: number }>();
  const low = useRef<HTMLVideoElement>(null);
  const high = useRef<HTMLVideoElement>(null);
  const output = useRef(activeRef);
  output.current = activeRef;
  const playingSource = useRef(false);
  const subtitleModes = useRef(new Map<string, TextTrackMode>());

  useLayoutEffect(() => {
    const element = low.current;
    output.current?.(element);
    return () => output.current?.(null);
  }, [preview, source]);

  useLayoutEffect(() => {
    const normal = low.current;
    const original = high.current;
    if (!wantsSource) setFailed(false);
    if (!normal || !original) return;
    const swap = (from: HTMLVideoElement, to: HTMLVideoElement, useSource: boolean) => {
      const playing = !from.paused && !from.ended;
      if (from.textTracks.length > 0) {
        for (const track of Array.from(from.textTracks)) subtitleModes.current.set(trackKey(track), track.mode);
      }
      transferSettings(from, to);
      for (const track of Array.from(to.textTracks)) {
        const mode = subtitleModes.current.get(trackKey(track));
        if (mode) track.mode = mode;
      }
      const time = mediaTime(from.currentTime, to);
      try {
        if (Math.abs(to.currentTime - time) > 0.08) to.currentTime = time;
      } catch {
        if (useSource) setFailed(true);
        return;
      }
      from.pause();
      playingSource.current = useSource;
      output.current?.(to);
      if (playing) void to.play().catch(() => {});
      else to.pause();
      setSourceVisible(useSource);
      if (showResolution && to.videoWidth && to.videoHeight) setSize({ width: to.videoWidth, height: to.videoHeight });
    };
    if (!wantsSource) {
      if (playingSource.current) swap(original, normal, false);
      return;
    }
    let seekPrepared = false;
    let sourceFailed = false;
    const ready = () => {
      if (sourceFailed || playingSource.current || original.readyState < 2) return;
      if (!seekPrepared) {
        seekPrepared = true;
        try {
          original.currentTime = mediaTime(normal.currentTime, original);
        } catch {
          fail();
          return;
        }
        if (original.seeking) return;
      }
      if (!original.seeking) swap(normal, original, true);
    };
    const fail = () => {
      sourceFailed = true;
      if (playingSource.current) swap(original, normal, false);
      setFailed(true);
    };
    original.addEventListener("canplay", ready);
    original.addEventListener("seeked", ready);
    original.addEventListener("error", fail);
    if (original.error) fail();
    else ready();
    return () => {
      original.removeEventListener("canplay", ready);
      original.removeEventListener("seeked", ready);
      original.removeEventListener("error", fail);
    };
  }, [failed, wantsSource, preview, source, showResolution]);

  // Low quality stays mounted so exit restores a ready stream. Only the
  // foreground element drives grid time and controls.
  const onLoadedMetadata: VideoHTMLAttributes<HTMLVideoElement>["onLoadedMetadata"] = event => {
    const { videoWidth, videoHeight } = event.currentTarget;
    if (showResolution && videoWidth && videoHeight) setSize({ width: videoWidth, height: videoHeight });
    props.onLoadedMetadata?.(event);
  };
  const lowProps = sourceVisible
    ? { ...props, onTimeUpdate: undefined, onEnded: undefined, onLoadedMetadata: undefined, onDurationChange: undefined, onEmptied: undefined }
    : { ...props, onLoadedMetadata };
  const highProps = sourceVisible
    ? { ...props, onLoadedMetadata }
    : { ...props, onTimeUpdate: undefined, onEnded: undefined, onLoadedMetadata: undefined, onDurationChange: undefined, onEmptied: undefined };
  return <>
    <video {...lowProps} data-preview-load-failed={previewFailed && !sourceVisible ? "" : undefined}
      onError={event => { setPreviewFailed(true); props.onError?.(event); }}
      onCanPlay={event => { setPreviewFailed(false); props.onCanPlay?.(event); }}
      ref={low} src={preview} style={sourceVisible ? { ...style, display: "none" } : style} />
    {((wantsSource && !failed) || sourceVisible) && <video {...highProps} ref={high} src={source} preload="auto"
      style={sourceVisible ? style : { ...style, display: "none" }} />}
    {controls && <NativeVideoControls video={sourceVisible ? high : low} />}
    {showResolution && size && <MediaResolution {...size} kind="video" besideBackground />}
    {wantsSource && !sourceVisible && !failed && <SourceLoading kind="video" />}
    {wantsSource && failed && <SourceUnavailable retry={() => setFailed(false)} />}
  </>;
}
