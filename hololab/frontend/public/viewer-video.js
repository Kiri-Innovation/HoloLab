import { connectViewerBus } from '/colmaputil/viewerBus.js';
import { subscribePreviewState } from '/viewer-preview.js';

export const VIDEO_PROGRESS_TOPIC = 'hololab:video/progress';

/** Connect one accessible range input to one HTML video. */
export function connectVideoProgress(video, slider, { topic = VIDEO_PROGRESS_TOPIC } = {}) {
  const bus = connectViewerBus();
  const listeners = new AbortController();
  const { signal } = listeners;
  let parallel = false;
  let gesture;
  let pending;
  let outgoing;
  let retry;
  const unsubscribe = subscribePreviewState(state => { parallel = state.isParallelPreview; });
  function apply() {
    if (pending === undefined || !Number.isFinite(video.duration) || video.duration <= 0 || !video.seekable.length) return;
    video.currentTime = pending * video.duration;
    pending = undefined;
  }
  function refresh() {
    apply();
    const ready = Number.isFinite(video.duration) && video.duration > 0;
    slider.disabled = !ready;
    if (ready && !gesture) slider.value = String(video.currentTime / video.duration);
  }
  bus.subscribe(topic, fraction => {
    if (gesture || typeof fraction !== 'number' || !(fraction >= 0 && fraction <= 1)) return;
    pending = fraction;
    apply();
  });
  function flush() {
    if (outgoing === undefined || !bus.publish(topic, outgoing)) return;
    outgoing = undefined;
    clearInterval(retry);
    retry = undefined;
  }
  function publish(fraction) {
    outgoing = fraction;
    flush();
    if (outgoing !== undefined && retry === undefined && window !== parent) {
      const started = performance.now();
      retry = setInterval(() => {
        flush();
        if (performance.now() - started > 2000) {
          clearInterval(retry);
          retry = undefined;
        }
      }, 50);
    }
  }
  function choose(fraction, moved = false) {
    if (gesture?.value === fraction) return;
    pending = fraction;
    apply();
    if (!gesture) return;
    gesture.value = fraction;
    slider.value = String(fraction);
    if (moved) gesture.moved = true;
    if (gesture.shared && moved && performance.now() - gesture.lastTime >= 50) {
      gesture.lastTime = performance.now();
      gesture.lastValue = fraction;
      publish(fraction);
    }
  }
  function move(event, moved) {
    if (gesture?.id !== event.pointerId) return;
    const { left, width } = slider.getBoundingClientRect();
    choose(Math.min(1, Math.max(0, (event.clientX - left - 7) / Math.max(1, width - 14))), moved);
  }
  function finish() {
    if (gesture?.shared && gesture.moved && gesture.value !== undefined && gesture.value !== gesture.lastValue) publish(gesture.value);
    const id = gesture?.id;
    gesture = undefined;
    if (id !== undefined && slider.hasPointerCapture(id)) slider.releasePointerCapture(id);
    refresh();
  }
  slider.min = '0';
  slider.max = '1';
  slider.step = 'any';
  slider.style.touchAction = 'none';
  slider.addEventListener('pointerdown', event => {
    if (event.button !== 0 || !event.isPrimary || slider.disabled || gesture) return;
    event.preventDefault();
    slider.focus({ preventScroll: true });
    slider.setPointerCapture(event.pointerId);
    gesture = { id: event.pointerId, shared: event.ctrlKey || parallel, lastTime: -Infinity };
    move(event, false);
  }, { signal });
  slider.addEventListener('pointermove', event => move(event, true), { signal });
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    slider.addEventListener(event, finish, { signal });
  }
  slider.addEventListener('input', () => choose(slider.valueAsNumber), { signal });
  slider.addEventListener('contextmenu', event => event.preventDefault(), { signal });
  window.addEventListener('blur', finish, { signal });
  for (const event of ['loadedmetadata', 'durationchange', 'progress', 'canplay', 'seeked', 'timeupdate', 'emptied']) {
    video.addEventListener(event, refresh, { signal });
  }
  refresh();
  function disconnect() {
    listeners.abort();
    clearInterval(retry);
    unsubscribe();
    bus.disconnect();
  }
  window.addEventListener('pagehide', disconnect, { signal });
  return disconnect;
}
