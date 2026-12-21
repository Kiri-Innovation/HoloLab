// Lightweight coordination for user-initiated manual node run dispatches.
//
// Browsers cap HTTP/1.1 connections per origin (typically 6). When thumbnails,
// periodic /analyze polls, and background Case polls saturate those slots, a
// manual POST /cases/.../run click can queue for 1.4–3.6 s before even leaving
// the browser. Pausing *new* low-priority background work during the brief
// dispatch window lets the user's click use an open socket immediately without
// faking any runtime state or skipping any server check.

type Listener = () => void;

let activeRunDispatches = 0;
const listeners = new Set<Listener>();
const waiters: Array<() => void> = [];

function notify() {
  for (const listener of listeners) listener();
  if (activeRunDispatches === 0 && waiters.length > 0) {
    const pending = waiters.splice(0, waiters.length);
    for (const resolve of pending) resolve();
  }
}

export function beginRunDispatch(): () => void {
  activeRunDispatches += 1;
  notify();
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    activeRunDispatches = Math.max(0, activeRunDispatches - 1);
    notify();
  };
}

export function isRunDispatchActive(): boolean {
  return activeRunDispatches > 0;
}

export function onRunDispatchChange(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function waitUntilNoRunDispatch(): Promise<void> {
  if (activeRunDispatches === 0) return Promise.resolve();
  return new Promise<void>((resolve) => {
    waiters.push(resolve);
  });
}
