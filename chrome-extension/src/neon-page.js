// Runs in the chat page's own JavaScript world at document_start: on gemini.google.com from manifest.json, and on
// the other chat sites a terminal picks (ChatGPT, Claude, ...) from the registration in src/background.js.
//
// Chrome holds back hidden tabs: a background tab, a minimized window, or one fully covered by the terminal.
// It pauses requestAnimationFrame there. Once a tab has been hidden for 5 minutes, it also runs a chain of
// timers only once a minute and no longer gives the page idle periods. Gemini finishes updating its page on
// animation frames (the reply's action row, the stop button turning back into send) and submits a message
// through timers and idle callbacks, so without this an autopilot turn stalls until the user looks at Chrome
// (checked Dec 2026). Other chat sites are built the same way.
//
// - Each frame request also gets a timer; whichever comes first runs the callback. In a visible tab the frame
//   wins and the timer is cancelled, so nothing changes there.
// - While src/neon.js (or src/web-chat.js) types a message or waits for a reply in a hidden tab, it wakes on the
//   service worker's clock and dispatches 'wg-run-frames' on each wake-up. Then the waiting frame callbacks and
//   idle callbacks run, and so do the timers that are due, each in a task of its own like the real thing.
//   Nothing runs before its time, and in a visible tab nothing changes.
(() => {
  if (window.__winGeminiFrames) return;
  window.__winGeminiFrames = true;

  const FALLBACK_MS = 200;
  const nativeRequest = window.requestAnimationFrame.bind(window);
  const nativeCancel = window.cancelAnimationFrame.bind(window);
  const nativeSetTimeout = window.setTimeout.bind(window);
  const nativeClearTimeout = window.clearTimeout.bind(window);
  const nativeRequestIdle = window.requestIdleCallback?.bind(window);
  const nativeCancelIdle = window.cancelIdleCallback?.bind(window);
  const frames = new Map(); // our id -> { run, frame, timer }
  const timers = new Map(); // timer id -> { at, fire }: timers set while the tab was hidden
  const idles = new Map(); // idle callback id -> run: requested while the tab was hidden
  const tasks = new MessageChannel(); // its messages are not held back in hidden tabs
  let nextId = 1;

  tasks.port1.onmessage = ({ data: [kind, id] }) => {
    if (kind === 'timer') timers.get(id)?.fire();
    // An idle period of its own, as long as Chrome's longest.
    const end = performance.now() + 50;
    if (kind === 'idle') idles.get(id)?.({ didTimeout: false, timeRemaining: () => Math.max(0, end - performance.now()) });
  };

  // After 5 minutes hidden, Chrome stops giving the page idle periods, and Gemini sends a message from one.
  if (nativeRequestIdle) {
    window.requestIdleCallback = function requestIdleCallback(callback, options) {
      if (!document.hidden) return nativeRequestIdle(callback, options);
      let id = null;
      const run = (deadline) => {
        if (!idles.delete(id)) return;
        nativeCancelIdle(id);
        callback(deadline);
      };
      id = nativeRequestIdle(run, options);
      idles.set(id, run);
      return id;
    };

    window.cancelIdleCallback = function cancelIdleCallback(id) {
      idles.delete(id);
      nativeCancelIdle(id);
    };
  }

  window.setTimeout = function setTimeout(handler, delay, ...args) {
    if (!document.hidden || typeof handler !== 'function') return nativeSetTimeout(handler, delay, ...args);
    let id = null;
    const fire = () => {
      if (!timers.delete(id)) return;
      nativeClearTimeout(id);
      handler.apply(window, args);
    };
    id = nativeSetTimeout(fire, delay);
    timers.set(id, { at: performance.now() + Math.max(0, Number(delay) || 0), fire });
    return id;
  };

  window.clearTimeout = function clearTimeout(id) {
    timers.delete(id);
    nativeClearTimeout(id);
  };

  window.requestAnimationFrame = function requestAnimationFrame(callback) {
    const id = nextId++;
    const run = (time) => {
      const entry = frames.get(id);
      if (!entry) return;
      frames.delete(id);
      nativeCancel(entry.frame);
      clearTimeout(entry.timer);
      callback(time);
    };
    frames.set(id, {
      run,
      frame: nativeRequest(run),
      timer: setTimeout(() => run(performance.now()), FALLBACK_MS),
    });
    return id;
  };

  window.cancelAnimationFrame = function cancelAnimationFrame(id) {
    const entry = frames.get(id);
    if (!entry) return;
    frames.delete(id);
    nativeCancel(entry.frame);
    clearTimeout(entry.timer);
  };

  document.addEventListener('wg-run-frames', () => {
    const now = performance.now();
    for (const { run } of [...frames.values()]) run(now);
    for (const [id, { at }] of timers) {
      if (at <= now) tasks.port2.postMessage(['timer', id]);
    }
    for (const id of idles.keys()) tasks.port2.postMessage(['idle', id]);
  });

  // The isolated-world content script (src/neon.js) cannot see this window's properties, but shares the DOM.
  // Mark the page once its root element exists; it usually does already at document_start.
  const mark = () => {
    if (!document.documentElement) return false;
    document.documentElement.dataset.winGeminiFrames = '1';
    return true;
  };
  if (!mark()) {
    const watcher = new MutationObserver(() => mark() && watcher.disconnect());
    watcher.observe(document, { childList: true });
  }
})();
