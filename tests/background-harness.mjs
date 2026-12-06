// Runs the extension's service worker (chrome-extension/src/background.js) in Node against stand-in chrome.*
// APIs and a stand-in chatcode terminal, then sends it neon.send requests the way the terminal does.
// Prints "passed", or the first failed check. Run by tests/test_background_worker.py.

const GEMINI = 'https://gemini.google.com';
const tabs = new Map(); // id -> tab
const calls = []; // [api, ...args]
let nextTabId = 100;
let nextWindowId = 10;
let onMessage = null; // the worker's runtime.onMessage listener

function addTab(props) {
  const tab = { id: nextTabId++, windowId: nextWindowId++, status: 'complete', active: true, discarded: false,
    autoDiscardable: true, lastAccessed: Date.now(), title: 'Google Gemini', ...props };
  tabs.set(tab.id, tab);
  return tab;
}

const listener = () => ({ addListener() {} });
globalThis.chrome = {
  runtime: {
    id: 'harness', getManifest: () => ({ version: 'test' }), sendMessage: async () => {},
    onMessage: { addListener(fn) { onMessage = fn; } }, onInstalled: listener(), onStartup: listener(),
  },
  storage: {
    local: { get: async (defaults) => defaults, set: async () => {} },
    session: { get: async () => ({}), set: async () => {} },
  },
  action: { setBadgeText() {}, setBadgeBackgroundColor() {}, setTitle() {} },
  alarms: { get: async () => null, create: async () => {}, onAlarm: listener() },
  commands: { getAll: async () => [], onCommand: listener() },
  tabs: {
    async query(filter) {
      return [...tabs.values()].filter((tab) =>
        (filter.windowId === undefined || tab.windowId === filter.windowId) &&
        (!filter.url || tab.url.startsWith(filter.url.replace(/\*$/, ''))) &&
        (filter.active === undefined || tab.active === filter.active));
    },
    async get(id) {
      if (!tabs.has(id)) throw new Error(`No tab with id: ${id}.`);
      return { ...tabs.get(id) };
    },
    async update(id, props) {
      calls.push(['tabs.update', id, props]);
      Object.assign(tabs.get(id), props);
      return { ...tabs.get(id) };
    },
    async reload(id) {
      calls.push(['tabs.reload', id]);
      Object.assign(tabs.get(id), { discarded: false, status: 'complete' });
    },
    onActivated: listener(), onUpdated: listener(), onRemoved: listener(),
  },
  windows: {
    async create(props) {
      calls.push(['windows.create', props]);
      const tab = addTab({ url: props.url });
      return { id: tab.windowId, tabs: [{ ...tab }] };
    },
    async update(id, props) {
      calls.push(['windows.update', id, props]);
    },
  },
  scripting: {
    async executeScript({ target, files, args }) {
      if (files) return [{}];
      const [command, params] = args;
      calls.push(['page', target.tabId, command, params]);
      const tab = tabs.get(target.tabId);
      if (tab.discarded) throw new Error('Cannot access contents of a discarded tab.');
      const path = new URL(tab.url).pathname;
      // Like Gemini, a new chat gets its own address just after the page answered.
      if (path === '/app' && params.submit) tab.url = `${GEMINI}/app/assigned${tab.id}`;
      return [{ result: { ok: true, result: { chat_path: path, submitted: params.submit, image_count: 0 } } }];
    },
  },
};

// One chatcode terminal on the first port.
let terminal = null;
const responses = new Map();
globalThis.fetch = async (url) => {
  if (!String(url).startsWith('http://127.0.0.1:17337/')) throw new TypeError('connection refused');
  return { ok: true, status: 200, text: async () => 'win-gemini-bridge/v1' };
};
globalThis.WebSocket = class {
  static OPEN = 1;
  readyState = 1;
  handlers = {};
  constructor(url) {
    terminal = this;
    setTimeout(() => {
      this.emit('open', {});
      this.emit('message', { data: JSON.stringify({ type: 'welcome', protocol: 'win-gemini-bridge/v1', server: 'chatcode',
        version: 'test', chat_provider: 'gemini', folder: 'D:/demo', session: 'demo-1' }) });
    });
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  emit(type, event) { this.handlers[type]?.(event); }
  send(raw) {
    const msg = JSON.parse(raw);
    if (msg.type === 'response') responses.get(msg.id)?.(msg);
  }
  close() {}
};

await import('../chrome-extension/src/background.js');
while (!terminal) await new Promise((resolve) => setTimeout(resolve, 10));
await new Promise((resolve) => setTimeout(resolve, 20));

let nextRequest = 1;
function neonSend(params) {
  const id = nextRequest++;
  return new Promise((resolve) => {
    responses.set(id, resolve);
    terminal.emit('message', { data: JSON.stringify({ type: 'request', id, method: 'neon.send',
      params: { text: 'hello', timeout_ms: 5000, ...params } }) });
  });
}

const failures = [];
function check(ok, message) {
  if (!ok) failures.push(message);
}
const since = (mark) => calls.slice(mark);
const created = (mark) => since(mark).filter(([api]) => api === 'windows.create').map(([, props]) => props);

// A new relay chat opens in a minimized, unfocused window of its own, and is kept from being unloaded.
let mark = calls.length;
let reply = await neonSend({ new_chat: true });
check(reply.ok, `new chat: ${reply.error}`);
check(JSON.stringify(created(mark)) === JSON.stringify([{ url: `${GEMINI}/app`, focused: false, state: 'minimized' }]),
  `new chat window: ${JSON.stringify(created(mark))}`);
const fresh = reply.result?.tab?.id;
check(since(mark).some(([api, id, props]) => api === 'tabs.update' && id === fresh && props.autoDiscardable === false),
  'the relay tab must not be discardable');
check(!since(mark).some(([api, , props]) => api === 'windows.update' || (api === 'tabs.update' && props.active)),
  'a submitted message must not bring the chat to the front');
check(reply.result?.chat_path === `/app/assigned${fresh}`, `the new chat's own address: ${reply.result?.chat_path}`);

// Its window was closed: the conversation opens again at its address.
tabs.get(fresh).url = `${GEMINI}/app/abc123`;
tabs.delete(fresh);
mark = calls.length;
reply = await neonSend({ tab_id: fresh, chat_path: '/app/abc123' });
check(reply.ok && reply.result.tab.id !== fresh, `closed chat: ${JSON.stringify(reply)}`);
check(created(mark)[0]?.url === `${GEMINI}/app/abc123` && created(mark)[0]?.state === 'minimized',
  `closed chat window: ${JSON.stringify(created(mark))}`);

// Its tab now shows another chat: that chat is left alone and the relay chat opens again.
const moved = addTab({ url: `${GEMINI}/app/other` });
mark = calls.length;
reply = await neonSend({ tab_id: moved.id, chat_path: '/app/xyz789' });
check(reply.ok && created(mark)[0]?.url === `${GEMINI}/app/xyz789`, `moved chat: ${JSON.stringify(reply)}`);
check(!since(mark).some(([api, id]) => api === 'page' && id === moved.id), 'the other chat must not be typed into');

// A blank chat that was never sent has no address to reopen: refuse, so the terminal uses the clipboard.
mark = calls.length;
reply = await neonSend({ tab_id: 9999, chat_path: '/app' });
check(!reply.ok && /closed or has left Gemini/.test(reply.error) && !created(mark).length,
  `unsent chat: ${JSON.stringify(reply)}`);

// Memory Saver unloaded the relay tab: reload it before typing.
const unloaded = addTab({ url: `${GEMINI}/u/1/app/def456`, discarded: true });
mark = calls.length;
reply = await neonSend({ tab_id: unloaded.id, chat_path: '/u/1/app/def456' });
check(reply.ok && since(mark).some(([api, id]) => api === 'tabs.reload' && id === unloaded.id),
  `unloaded tab: ${JSON.stringify(reply)}`);

// Text left in the box for the user (not submitted) brings the chat to the front.
mark = calls.length;
reply = await neonSend({ tab_id: unloaded.id, chat_path: '/u/1/app/def456', submit: false });
check(reply.ok && since(mark).some(([api, , props]) => api === 'windows.update' && props.focused),
  `draft for the user: ${JSON.stringify(reply)}`);

// A hidden Gemini tab waits on the worker's clock: its wg:tick is answered after the time it asks for.
const asked = Date.now();
const answered = await new Promise((resolve) => {
  const keepOpen = onMessage({ type: 'wg:tick', ms: 80 }, { id: 'harness', tab: { id: unloaded.id } }, () => resolve(Date.now()));
  check(keepOpen === true, 'the tick answer comes later, so the message channel stays open');
  setTimeout(() => resolve(null), 2000);
});
check(answered && answered - asked >= 70, `tick answered after ${answered && answered - asked} ms`);
// Only content scripts in tabs get one; nothing else may hold the worker's message channel open.
check(onMessage({ type: 'wg:tick', ms: 80 }, { id: 'harness' }, () => {}) === undefined, 'a tick without a tab is ignored');

console.log(failures.length ? failures.join('\n') : 'passed');
process.exit(0);
