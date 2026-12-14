// Runs the extension's service worker (chrome-extension/src/background.js) in Node against stand-in chrome.*
// APIs and a stand-in chatcode terminal, then sends it neon.send and chat.send requests the way the terminal does.
// Prints "passed", or the failed checks. Run by tests/test_background_worker.py.

const GEMINI = 'https://gemini.google.com';
const CHATGPT = 'https://chatgpt.com';
const redirects = new Map(); // address -> where the site sends a new window instead (a sign-in page)
let registered = null; // the page shim's content script registration
const tabs = new Map(); // id -> tab
const calls = []; // [api, ...args]
let nextTabId = 100;
let nextWindowId = 10;
let onMessage = null; // the worker's runtime.onMessage listener
const onTabRemoved = []; // the worker's tabs.onRemoved listeners
const events = []; // events the worker sent the terminal
const watching = new Map(); // tab id -> the delivery its page watches for an answer (src/web-chat.js)
const groups = new Map(); // tab group id -> { id, title, color }
let nextGroupId = 1;
const pageTags = new Map(); // tab id -> the session tag its page shows (readSessionTag)
const windowStates = new Map(); // window id -> 'minimized' | 'normal'
let deliverError = null; // why the next chat page cannot take a message (src/web-chat.js)
let neonError = null; // why the next Gemini page cannot take a message (src/neon.js)
const badges = new Map(); // tab id, or 'state' for the extension's own -> { text, color, title }
const badgeOf = (tabId) => {
  const key = tabId ?? 'state';
  if (!badges.has(key)) badges.set(key, {});
  return badges.get(key);
};
// The badge Chrome shows on a tab: the tab's own, else the extension's.
const shownBadge = (tabId) => ({ ...badges.get('state'), ...badges.get(tabId) });

function addTab(props) {
  const tab = { id: nextTabId++, windowId: nextWindowId++, status: 'complete', active: true, discarded: false,
    autoDiscardable: true, lastAccessed: Date.now(), title: 'Google Gemini', groupId: -1, ...props };
  tabs.set(tab.id, tab);
  return tab;
}

const listener = () => ({ addListener() {} });
globalThis.chrome = {
  runtime: {
    getURL: path => 'chrome-extension://harness/' + path,
    id: 'harness', getManifest: () => ({ version: 'test' }), sendMessage: async () => {},
    onMessage: { addListener(fn) { onMessage = fn; } }, onInstalled: listener(), onStartup: listener(),
  },
  storage: {
    local: { get: async (defaults) => ({ ...defaults, ...stored }), set: async (data) => Object.assign(stored, data) },
    session: { get: async () => ({}), set: async () => {} },
  },
  action: {
    async setBadgeText({ tabId, text }) { badgeOf(tabId).text = text; },
    async setBadgeBackgroundColor({ tabId, color }) { badgeOf(tabId).color = color; },
    async setTitle({ tabId, title }) { badgeOf(tabId).title = title; },
  },
  alarms: { get: async () => null, create: async () => {}, onAlarm: listener() },
  commands: { getAll: async () => [], onCommand: listener() },
  tabs: {
    async create(props) {
      calls.push(['tabs.create', props]);
      const tab = addTab({ ...props, url: redirects.get(props.url) || props.url, title: 'Chat' });
      return { ...tab };
    },
    async query(filter) {
      return [...tabs.values()].filter((tab) =>
        (filter.windowId === undefined || tab.windowId === filter.windowId) &&
        (!filter.url || tab.url.startsWith(filter.url.replace(/\*$/, ''))) &&
        (filter.active === undefined || tab.active === filter.active));
    },
    get(id) {
      if (!Number.isInteger(id) || id < 0) throw new Error('Value must be at least 0.');
      if (!tabs.has(id)) return Promise.reject(new Error(`No tab with id: ${id}.`));
      return Promise.resolve({ ...tabs.get(id) });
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
    async group({ tabIds }) {
      const id = nextGroupId++;
      groups.set(id, { id, title: '', color: 'grey' });
      tabs.get(tabIds).groupId = id;
      calls.push(['group', tabIds, id]);
      return id;
    },
    async ungroup(id) {
      calls.push(['ungroup', id]);
      tabs.get(id).groupId = -1;
    },
    onActivated: listener(), onUpdated: listener(), onRemoved: { addListener(fn) { onTabRemoved.push(fn); } },
  },
  tabGroups: {
    async get(id) {
      if (!groups.has(id)) throw new Error(`No group with id: ${id}.`);
      return { ...groups.get(id) };
    },
    async update(id, props) {
      calls.push(['groupUpdate', id, props]);
      Object.assign(groups.get(id), props);
      return { ...groups.get(id) };
    },
    async query() {
      return [...groups.values()];
    },
  },
  windows: {
    async create(props) {
      calls.push(['windows.create', props]);
      const tab = addTab({ url: redirects.get(props.url) || props.url, title: 'Chat' });
      windowStates.set(tab.windowId, props.state || 'normal');
      return { id: tab.windowId, tabs: [{ ...tab }] };
    },
    async get(id) {
      return { id, state: windowStates.get(id) || 'normal' };
    },
    async update(id, props) {
      calls.push(['windows.update', id, props]);
      if (props.state) windowStates.set(id, props.state);
    },
  },
  scripting: {
    async getRegisteredContentScripts({ ids }) {
      return registered && ids.includes(registered.id) ? [registered] : [];
    },
    async registerContentScripts([script]) {
      calls.push(['registerContentScripts', script]);
      registered = script;
    },
    async updateContentScripts([script]) {
      calls.push(['updateContentScripts', script]);
      registered = script;
    },
    async executeScript({ target, files, func, args, world }) {
      if (files) {
        calls.push(['inject', target.tabId, files[0], world || 'ISOLATED']);
        return [{}];
      }
      if (func?.name === 'deliverToChat') {
        // Like a chat site, a new chat gets its own address once its message is in.
        const [params] = args;
        if (params.retrieve) {
          calls.push(['retrieve', target.tabId, params]);
          return [{ documentId: `doc${target.tabId}`, result: { text: 'Recovered answer', code_blocks: [] } }];
        }
        calls.push(['deliver', target.tabId, params]);
        const tab = tabs.get(target.tabId);
        if (deliverError) {
          return [{ documentId: `doc${tab.id}`, result: typeof deliverError === 'string' ? { error: deliverError } : deliverError }];
        }
        if (params.new_chat && params.submit) tab.url = `${CHATGPT}/c/assigned${tab.id}`;
        if (params.submit) watching.set(tab.id, params.delivery_id);
        return [{ documentId: `doc${tab.id}`, result: { submitted: params.submit, chat_path: tab.url } }];
      }
      if (func?.name === 'markChatPage') {
        calls.push(['mark', target.tabId, args[1]]);
        return [{ result: true }];
      }
      if (func?.name === 'readSessionTag') {
        calls.push(['readTag', target.tabId]);
        return [{ result: pageTags.get(target.tabId) ?? null }];
      }
      if (func?.name === 'finishWatch') {
        calls.push(['finish', target.tabId, ...args]);
        return [{ documentId: `doc${target.tabId}`, result: watching.get(target.tabId) === args[0] }];
      }
      const [command, params] = args;
      calls.push(['page', target.tabId, command, params]);
      const tab = tabs.get(target.tabId);
      if (tab.discarded) throw new Error('Cannot access contents of a discarded tab.');
      if (neonError && command === 'send') return [{ result: { ok: false, error: neonError } }];
      const path = new URL(tab.url).pathname;
      // Like Gemini, a new chat gets its own address just after the page answered.
      if (path === '/app' && params.submit) tab.url = `${GEMINI}/app/assigned${tab.id}`;
      return [{ result: { ok: true, result: { chat_path: path, submitted: params.submit, image_count: 0 } } }];
    },
  },
};

// One chatcode terminal on the first port.
let terminal = null;
const sockets = []; // the addresses the worker connected to
const hellos = []; // the hello messages it sent
// While set, the terminal works with Chrome in another profile: a connection hears which terminal it is and is
// refused, unless it takes the terminal over.
let busyServer = null;
const responses = new Map();
let revision = 'original';
globalThis.fetch = async (url) => {
  if (url.startsWith('chrome-extension://harness/')) {
    if (url.endsWith('manifest.json')) return new Response('{"version":"test","manifest_version":3}');
    return new Response(url.endsWith('background.js') ? revision : url);
  }
  if (!String(url).startsWith('http://127.0.0.1:17337/')) throw new TypeError('connection refused');
  if (busyServer) return { ok: true, status: 200, text: async () => JSON.stringify({
    protocol: 'win-gemini-bridge/v1', busy: true, ...busyServer,
  }) };
  return { ok: true, status: 200, text: async () => 'win-gemini-bridge/v1' };
};
globalThis.WebSocket = class {
  static OPEN = 1;
  readyState = 1;
  handlers = {};
  constructor(url) {
    terminal = this;
    sockets.push(url);
    setTimeout(() => {
      if (busyServer && !url.endsWith('?takeover=1')) {
        this.emit('message', { data: JSON.stringify({ type: 'busy', ...busyServer }) });
        this.emit('close', { code: 4002, reason: 'busy' });
        return;
      }
      this.emit('open', {});
      this.emit('message', { data: JSON.stringify({ type: 'welcome', protocol: 'win-gemini-bridge/v1', server: 'chatcode',
        version: 'test', chat_provider: 'gemini', folder: 'D:/demo', session: 'demo-1', ui_url: 'http://127.0.0.1:19000' }) });
    });
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  emit(type, event) { this.handlers[type]?.(event); }
  send(raw) {
    const msg = JSON.parse(raw);
    if (msg.type === 'hello') hellos.push(msg);
    if (msg.type === 'response') responses.get(msg.id)?.(msg);
    if (msg.type === 'event') events.push(msg);
  }
  close() {}
};

const stored = {};
await import('../chrome-extension/src/background.js');
while (!terminal) await new Promise((resolve) => setTimeout(resolve, 10));
await new Promise((resolve) => setTimeout(resolve, 20));

let nextRequest = 1;
function request(method, params) {
  const id = nextRequest++;
  return new Promise((resolve) => {
    responses.set(id, resolve);
    terminal.emit('message', { data: JSON.stringify({ type: 'request', id, method, params }) });
  });
}
const neonSend = (params) => request('neon.send', { text: 'hello', timeout_ms: 5000, ...params });

const failures = [];
function check(ok, message) {
  if (!ok) failures.push(message);
}
const since = (mark) => calls.slice(mark);
const created = (mark) => since(mark).filter(([api]) => api === 'tabs.create').map(([, props]) => props);
const workspace = addTab({ url: 'http://127.0.0.1:19000/', title: 'chatcode', windowId: 2, index: 3 });
addTab({ url: 'http://127.0.0.1:19001/', title: 'chatcode', windowId: 3, index: 0, active: true });
const adjacent = (url, active = false) => ({ url, windowId: workspace.windowId, active, index: workspace.index + 1 });

// A new relay chat opens in a minimized, unfocused window of its own, and is kept from being unloaded.
let mark = calls.length;
let reply = await neonSend({ new_chat: true });
check(reply.ok, `new chat: ${reply.error}`);
check(JSON.stringify(created(mark)) === JSON.stringify([adjacent(`${GEMINI}/app`)]),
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
check(JSON.stringify(created(mark)[0]) === JSON.stringify(adjacent(`${GEMINI}/app/abc123`)),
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

// ---------------------------------------------------------------------------- another chat site, picked in the web UI

const webSend = (params) => request('chat.send', { text: 'hello', url: `${CHATGPT}/`, name: 'ChatGPT',
  selectors: { composer: '#prompt-textarea' }, submit: true, delivery_id: `d${nextRequest}`, ...params });

// Until the terminal picks a chat site, chat.send is refused.
reply = await webSend({ new_chat: true });
check(!reply.ok && /not picked a chat site/.test(reply.error), `before the switch: ${JSON.stringify(reply)}`);

// The terminal switches to ChatGPT: the extension follows its info message.
terminal.emit('message', { data: JSON.stringify({ type: 'info', folder: 'D:/demo', session: 'demo-1', chat_provider: 'web' }) });

// A new ChatGPT chat opens in a minimized window of its own, even when the previous tab ID is -1.
mark = calls.length;
reply = await webSend({ new_chat: true, reuse_tab_id: -1 });
check(reply.ok && reply.result.submitted, `new ChatGPT chat: ${JSON.stringify(reply)}`);
check(JSON.stringify(created(mark)) === JSON.stringify([adjacent(`${CHATGPT}/`)]),
  `ChatGPT window: ${JSON.stringify(created(mark))}`);
const registration = since(mark).find(([api]) => api === 'registerContentScripts')?.[1];
check(registration?.world === 'MAIN' && registration.runAt === 'document_start' &&
  JSON.stringify(registration.matches) === JSON.stringify(['https://chatgpt.com/*']), `shim registration: ${JSON.stringify(registration)}`);
const chatTab = reply.result.tab.id;
check(since(mark).some(([api, id, file, world]) => api === 'inject' && id === chatTab && file === 'src/neon-page.js' && world === 'MAIN'),
  'the open page gets the shim too');
check(since(mark).some(([api, id, props]) => api === 'tabs.update' && id === chatTab && props.autoDiscardable === false),
  'the ChatGPT tab must not be discardable');
check(!since(mark).some(([api, , props]) => api === 'windows.update' || (api === 'tabs.update' && props.active)),
  'a submitted message must not bring ChatGPT to the front');
const deliver = since(mark).find(([api]) => api === 'deliver')?.[2];
check(deliver?.site === 'ChatGPT' && deliver.selectors.composer === '#prompt-textarea' && deliver.url === `${CHATGPT}/`,
  `delivery: ${JSON.stringify(deliver)}`);
const chatPath = reply.result.chat_path;

// The next message goes to the same conversation, even when it was sent from the new-chat address.
for (const path of [chatPath, `${CHATGPT}/`]) {
  mark = calls.length;
  reply = await webSend({ tab_id: chatTab, chat_path: path });
  check(reply.ok && !created(mark).length && since(mark).some(([api, id]) => api === 'deliver' && id === chatTab),
    `follow-up from ${path}: ${JSON.stringify(reply)}`);
}

// A new chat reuses the window of the last one.
mark = calls.length;
reply = await webSend({ new_chat: true, reuse_tab_id: chatTab });
check(reply.ok && reply.result.tab.id === chatTab && !created(mark).length &&
  since(mark).some(([api, id, props]) => api === 'tabs.update' && id === chatTab && props.url === `${CHATGPT}/`),
  `reused window: ${JSON.stringify(reply)}`);

// Its window was closed: the conversation opens again at its address.
const conversation = reply.result.chat_path;
tabs.delete(chatTab);
mark = calls.length;
reply = await webSend({ tab_id: -1, chat_path: conversation });
check(reply.ok && JSON.stringify(created(mark)[0]) === JSON.stringify(adjacent(conversation)),
  `closed ChatGPT chat: ${JSON.stringify(reply)} ${JSON.stringify(created(mark))}`);

// The page reports that ChatGPT dropped the message (signed out, "Sign in to continue"): the terminal hears why.
const reopened = reply.result.tab.id;
reply = await webSend({ tab_id: reopened, chat_path: conversation, delivery_id: 'dropped' });
const page = { id: 'harness', frameId: 0, origin: CHATGPT, documentId: `doc${reopened}`, tab: { ...tabs.get(reopened) } };
let heard = events.length;
onMessage({ type: 'wg:chat-reply', delivery_id: 'dropped', chat_path: tabs.get(reopened).url,
  error: 'ChatGPT took the message back without answering.' }, page);
let event = events[heard];
check(event?.event === 'chat_reply' && event.data.delivery_id === 'dropped' && event.data.error === 'ChatGPT took the message back without answering.' &&
  !('text' in event.data), `dropped message: ${JSON.stringify(events.slice(heard))}`);
onMessage({ type: 'wg:chat-reply', delivery_id: 'dropped', chat_path: tabs.get(reopened).url, text: 'late' }, page);
check(events.length === heard + 1, 'nothing more is forwarded for a delivery already answered');

// The message went from the page and the page looked again: what it saw goes to the terminal's log, and a pause
// says so, so the terminal does not send the message again.
reply = await webSend({ tab_id: reopened, chat_path: conversation, delivery_id: 'lost' });
heard = events.length;
const recheck = { type: 'wg:chat-recheck', delivery_id: 'lost', chat_path: tabs.get(reopened).url, outcome: 'paused',
  hidden: true, scrolled: true, waited_ms: 5012.7, turns_at_send: 3, before: { prompt: false, reply: false, turns: 1 },
  after: { prompt: 'yes', reply: false, here: true, busy: true, in_box: false, turns: -4, extra: 'dropped' } };
onMessage(recheck, page);
onMessage({ ...recheck, delivery_id: 'dropped' }, page); // not the awaited message: not forwarded
onMessage({ type: 'wg:chat-reply', delivery_id: 'lost', chat_path: tabs.get(reopened).url, paused: true,
  error: 'ChatGPT no longer shows the message, even scrolled to the end of the conversation.' }, page);
const [rechecked, paused] = events.slice(heard);
check(events.length === heard + 2 && rechecked?.event === 'chat_recheck' && rechecked.data.delivery_id === 'lost' &&
  rechecked.data.tab?.id === reopened && rechecked.data.outcome === 'paused' && rechecked.data.hidden === true &&
  rechecked.data.scrolled === true && rechecked.data.waited_ms === 5012 && rechecked.data.turns_at_send === 3 &&
  JSON.stringify(rechecked.data.before) === JSON.stringify({ prompt: false, reply: false, here: false, busy: false, in_box: false, turns: 1 }) &&
  JSON.stringify(rechecked.data.after) === JSON.stringify({ prompt: false, reply: false, here: true, busy: true, in_box: false, turns: 0 }),
  `recheck: ${JSON.stringify(events.slice(heard))}`);
check(paused?.event === 'chat_reply' && paused.data.paused === true && /no longer shows the message/.test(paused.data.error),
  `paused: ${JSON.stringify(paused)}`);

// While ChatGPT answers, the page tells the terminal what it sees.
reply = await webSend({ tab_id: reopened, chat_path: conversation, delivery_id: 'slow' });
heard = events.length;
const progress = { type: 'wg:chat-progress', delivery_id: 'slow', chat_path: tabs.get(reopened).url, chars: 7, busy: true,
  guessed: false, text: 'Here is', code_blocks: [{ lang: 'json', code: '{}' }] };
onMessage(progress, page);
onMessage({ ...progress, delivery_id: 'dropped' }, page);
onMessage(progress, { ...page, documentId: 'another-document' });
const { text: _text, code_blocks: _blocks, ...unchanged } = progress; // the answer has not changed since
onMessage(unchanged, page);
event = events[heard];
check(event?.event === 'chat_progress' && event.data.delivery_id === 'slow' && event.data.chars === 7 &&
  event.data.busy === true && event.data.guessed === false && event.data.text === 'Here is' &&
  event.data.code_blocks?.[0]?.code === '{}' && event.data.tab?.id === reopened, `progress: ${JSON.stringify(events.slice(heard))}`);
check(events.length === heard + 2 && events[heard + 1].event === 'chat_progress' && !('text' in events[heard + 1].data),
  `only progress about the awaited answer is forwarded: ${JSON.stringify(events.slice(heard))}`);

// "Use the answer so far": the page is asked for the answer it shows, which comes as the reply.
mark = calls.length;
reply = await request('chat.finish', { delivery_id: 'slow' });
check(reply.ok && reply.result.finishing === true &&
  since(mark).some(([api, id, delivery]) => api === 'finish' && id === reopened && delivery === 'slow'),
  `finish: ${JSON.stringify(reply)}`);
reply = await request('chat.finish', { delivery_id: 'dropped' });
check(!reply.ok && /not waiting for an answer/.test(reply.error), `finish an answered delivery: ${JSON.stringify(reply)}`);
heard = events.length;
onMessage({ type: 'wg:chat-reply', delivery_id: 'slow', chat_path: tabs.get(reopened).url, text: 'Here is the start', code_blocks: [] }, page);
check(events[heard]?.event === 'chat_reply' && events[heard].data.text === 'Here is the start',
  `answer so far: ${JSON.stringify(events.slice(heard))}`);

// The page reloaded while ChatGPT answered, so nothing watches for the answer there: say so, and stop waiting.
reply = await webSend({ tab_id: reopened, chat_path: conversation, delivery_id: 'reloaded' });
watching.delete(reopened);
reply = await request('chat.finish', { delivery_id: 'reloaded' });
check(!reply.ok && /no longer watching the ChatGPT page: it may have reloaded/.test(reply.error), `finish after a reload: ${JSON.stringify(reply)}`);
heard = events.length;
onMessage({ type: 'wg:chat-reply', delivery_id: 'reloaded', chat_path: tabs.get(reopened).url, text: 'late' }, page);
check(events.length === heard, 'the terminal no longer waits for that answer');

// Recover a completed reply after the original watch was lost, without another submission.
mark = calls.length;
reply = await request('chat.retrieve', { tab_id: reopened, text: 'last relay message', selectors: {} });
check(reply.ok && reply.result.text === 'Recovered answer' && reply.result.tab.id === reopened,
  `retrieve after reload: ${JSON.stringify(reply)}`);
check(since(mark).some(([api, id]) => api === 'retrieve' && id === reopened) &&
  !since(mark).some(([api]) => api === 'deliver'), 'retrieval must not submit another message');
reply = await request('chat.retrieve', { tab_id: -1, text: 'last relay message' });
check(!reply.ok, 'retrieval must reject a different tab');

// The ChatGPT tab closes while it answers: the terminal stops waiting.
reply = await webSend({ tab_id: reopened, chat_path: conversation, delivery_id: 'closing' });
tabs.delete(reopened);
heard = events.length;
for (const fn of onTabRemoved) fn(reopened, { windowId: 1, isWindowClosing: true });
event = events[heard];
check(event?.event === 'chat_reply' && event.data.delivery_id === 'closing' &&
  event.data.error === 'The ChatGPT tab was closed before it answered.', `closed while answering: ${JSON.stringify(events.slice(heard))}`);
for (const fn of onTabRemoved) fn(reopened, { windowId: 1, isWindowClosing: true });
check(events.length === heard + 1, 'a closed tab is reported once');

// A signed-out site sends its window elsewhere: say so, and type nothing.
redirects.set(`${CHATGPT}/`, 'https://auth.openai.com/log-in');
mark = calls.length;
reply = await webSend({ new_chat: true });
check(!reply.ok && /ChatGPT sent its tab to auth\.openai\.com: sign in/.test(reply.error) &&
  !since(mark).some(([api]) => api === 'deliver'), `sign-in page: ${JSON.stringify(reply)}`);
redirects.clear();

// Back to Gemini: chat.send is refused again.
terminal.emit('message', { data: JSON.stringify({ type: 'info', folder: 'D:/demo', session: 'demo-1', chat_provider: 'gemini' }) });
reply = await webSend({ new_chat: true });
check(!reply.ok, 'chat.send after switching back to Gemini');

// ---------------------------------------------------------------------------- linked chats, in the terminal's color

const settle = () => new Promise((resolve) => setTimeout(resolve, 30));
const groupOf = (id) => groups.get(tabs.get(id)?.groupId);
const marks = (mark, id) => since(mark).filter(([api, tab]) => api === 'mark' && tab === id).map(([, , m]) => m);

// The terminal's color arrives: its chat tab joins a tab group of that color, and its page gets a stripe.
const gemini = (await neonSend({ new_chat: true })).result.tab.id;
mark = calls.length;
terminal.emit('message', { data: JSON.stringify({ type: 'info', folder: 'D:/demo', session: 'demo-1', color: 'green', chat_provider: 'gemini' }) });
await settle();
check(groupOf(gemini)?.color === 'green' && groupOf(gemini)?.title === '>_demo', `colored chat: ${JSON.stringify(groupOf(gemini))}`);
check(JSON.stringify(marks(mark, gemini)) === JSON.stringify([{ color: '#16a34a', label: 'chatcode \u00b7 demo' }]),
  `stripe: ${JSON.stringify(marks(mark, gemini))}`);
// The badge on the chat tab has the terminal's color too.
const badge = (id) => `${shownBadge(id).text} ${shownBadge(id).color}`;
check(badge(gemini) === 'ON #16a34a' && /terminal in demo/.test(shownBadge(gemini).title), `chat badge: ${JSON.stringify(shownBadge(gemini))}`);

// Gemini replies name the terminal whose chat they come from.
const stranger = addTab({ url: `${GEMINI}/app/stranger`, title: 'Someone else' });
heard = events.length;
onMessage({ type: 'wg:neon-reply', reply: { chat_path: tabs.get(gemini).url.replace(GEMINI, ''), text: 'hi' } },
  { id: 'harness', tab: { ...tabs.get(gemini) } });
onMessage({ type: 'wg:neon-reply', reply: { chat_path: '/app/stranger', text: 'hi' } }, { id: 'harness', tab: { ...stranger } });
check(events[heard]?.data?.owner_session === 'demo-1' && events[heard + 1]?.data?.owner_session === '',
  `reply owners: ${JSON.stringify(events.slice(heard).map((e) => e.data.owner_session))}`);

// chat.tabs lists the chat sites' tabs: whose chat each one is, and the session tag its page shows.
const oldChat = addTab({ url: `${CHATGPT}/c/old`, title: 'Old project chat' });
pageTags.set(oldChat.id, 'demo-1');
const sleeping = addTab({ url: `${CHATGPT}/c/asleep`, title: 'Unloaded', discarded: true });
addTab({ url: 'https://example.com/', title: 'Not a chat' });
reply = await request('chat.tabs', {});
const listed = new Map((reply.result?.tabs || []).map((tab) => [tab.id, tab]));
check(listed.get(oldChat.id)?.session_tag === 'demo-1' && listed.get(oldChat.id)?.owner === null, `old chat: ${JSON.stringify(listed.get(oldChat.id))}`);
check(listed.get(gemini)?.owner?.session === 'demo-1' && listed.get(gemini).owner.color === 'green', `own chat: ${JSON.stringify(listed.get(gemini))}`);
check(listed.has(sleeping.id) && listed.get(sleeping.id).session_tag === null &&
  !calls.some(([api, id]) => api === 'readTag' && id === sleeping.id), 'an unloaded tab is listed without reading it');
check(![...listed.values()].some((tab) => tab.url.startsWith('https://example.com')), 'other sites are not listed');

// chat.link makes the old ChatGPT conversation the terminal's chat: it takes the color, the Gemini chat loses it.
mark = calls.length;
reply = await request('chat.link', { tab_id: oldChat.id });
await settle();
check(reply.ok && reply.result.chat_path === `${CHATGPT}/c/old` && reply.result.tab.id === oldChat.id, `link: ${JSON.stringify(reply)}`);
check(groupOf(oldChat.id)?.color === 'green' && tabs.get(gemini).groupId === -1, 'the color moves to the linked chat');
// The badge too: the Gemini chat no terminal uses now invites you to link it, and other pages show the extension's state.
const notAChat = [...tabs.values()].find((tab) => tab.url === 'https://example.com/').id;
check(badge(oldChat.id) === 'ON #16a34a' && badge(gemini) === 'LINK #6b7280' && badge(notAChat) === 'ON #334155',
  `badges after linking: ${badge(oldChat.id)}, ${badge(gemini)}, ${badge(notAChat)}`);
check(JSON.stringify(marks(mark, gemini)) === '[null]', `the Gemini stripe goes: ${JSON.stringify(marks(mark, gemini))}`);
check(tabs.get(oldChat.id).autoDiscardable === false &&
  since(mark).some(([api, id, file]) => api === 'inject' && id === oldChat.id && file === 'src/neon-page.js'), 'the linked chat is kept going');
// Switching to ChatGPT keeps that chat, and the next message goes there, with no new window.
terminal.emit('message', { data: JSON.stringify({ type: 'info', folder: 'D:/demo', session: 'demo-1', color: 'green', chat_provider: 'web' }) });
mark = calls.length;
reply = await webSend({ tab_id: oldChat.id, chat_path: `${CHATGPT}/c/old` });
check(reply.ok && !created(mark).length && since(mark).some(([api, id]) => api === 'deliver' && id === oldChat.id),
  `message to the linked chat: ${JSON.stringify(reply)}`);

// What cannot be linked.
reply = await request('chat.link', { tab_id: [...tabs.values()].find((tab) => tab.url === 'https://example.com/').id });
check(!reply.ok && /cannot type into https:\/\/example\.com/.test(reply.error), `a page that is no chat: ${JSON.stringify(reply)}`);
reply = await request('chat.link', { tab_id: oldChat.id, chat_path: `${CHATGPT}/c/another` });
check(!reply.ok && /another conversation/.test(reply.error), `a tab that moved on: ${JSON.stringify(reply)}`);
reply = await request('chat.link', { tab_id: 99999 });
check(!reply.ok && /closed/.test(reply.error), `a closed tab: ${JSON.stringify(reply)}`);

// From the popup: the chat tab the user looks at is linked to the terminal they pick, which hears about it.
for (const tab of tabs.values()) tab.active = false;
const popupChat = addTab({ url: `${GEMINI}/app/popup`, title: 'Chat from the popup' });
const popup = (msg) => new Promise((resolve) => onMessage(msg, { id: 'harness' }, resolve));
let answer = await popup({ type: 'wg:active-chat' });
check(answer.ok && answer.chat?.id === popupChat.id && answer.chat.site === 'gemini' && answer.chat.owner_port === null,
  `active chat: ${JSON.stringify(answer)}`);
heard = events.length;
answer = await popup({ type: 'wg:link-tab', port: 17337 });
await settle();
check(answer.ok && events[heard]?.event === 'chat_linked' && events[heard].data.tab.id === popupChat.id &&
  events[heard].data.chat_path === '/app/popup', `popup link: ${JSON.stringify(answer)} ${JSON.stringify(events.slice(heard))}`);
check(groupOf(popupChat.id)?.color === 'green' && tabs.get(oldChat.id).groupId === -1, 'the popup link moves the color');
check(badge(popupChat.id) === 'ON #16a34a' && badge(oldChat.id) === 'LINK #6b7280', 'and the badge color');
answer = await popup({ type: 'wg:active-chat' });
check(answer.chat?.owner_port === 17337, `the popup shows whose chat it is: ${JSON.stringify(answer)}`);

// ---------------------------------------------------------------------------- the chat window

// A message the page cannot take: its tab stays the terminal's chat, in its color, and the terminal hears which it is,
// so sending again uses that window rather than opening another.
deliverError = { error: "ChatGPT's message box already holds text that chatcode did not type (\"my notes\").", stage: 'acceptance' };
reply = await webSend({ new_chat: true });
deliverError = null;
await settle();
const failedTab = reply.tab?.id;
check(!reply.ok && /my notes/.test(reply.error) && reply.stage === 'acceptance' && tabs.has(failedTab) && reply.chat_path === `${CHATGPT}/`,
  `a message the page refused names its tab and stage: ${JSON.stringify(reply)}`);
check(groupOf(failedTab)?.color === 'green', 'the tab of a refused message has the terminal\'s color');
mark = calls.length;
reply = await webSend({ new_chat: true, reuse_tab_id: failedTab });
check(reply.ok && reply.result.tab.id === failedTab && !created(mark).length, `sending again reuses its window: ${JSON.stringify(reply)}`);
neonError = "Gemini's prompt box already holds text that chatcode did not type (\"draft\").";
terminal.emit('message', { data: JSON.stringify({ type: 'info', folder: 'D:/demo', session: 'demo-1', color: 'green', chat_provider: 'gemini' }) });
reply = await neonSend({ new_chat: true });
neonError = null;
// A new Gemini chat keeps the account of the Gemini tab used last: /app, or /u/1/app.
check(!reply.ok && /draft/.test(reply.error) && tabs.has(reply.tab?.id) && /^(\/u\/\d+)?\/app$/.test(reply.chat_path) &&
  reply.chat_path === new URL(reply.tab.url).pathname,
  `a Gemini message the page refused names its tab: ${JSON.stringify(reply)}`);

// chat.show brings the chat's minimized window back and to the front; chat.reload loads its page again.
const geminiTab = reply.tab.id;
windowStates.set(tabs.get(geminiTab).windowId, 'minimized'); // legacy window still restores correctly
mark = calls.length;
reply = await request('chat.show', { tab_id: geminiTab });
check(reply.ok && reply.result.opened === false && reply.result.tab.id === geminiTab, `show: ${JSON.stringify(reply)}`);
check(since(mark).some(([api, , props]) => api === 'windows.update' && props.focused && props.state === 'normal') &&
  since(mark).some(([api, id, props]) => api === 'tabs.update' && id === geminiTab && props.active), 'the window is restored and in front');
mark = calls.length;
reply = await request('chat.show', { tab_id: geminiTab });
check(!since(mark).some(([api, , props]) => api === 'windows.update' && props.state), 'a window already shown keeps its size');
reply = await request('chat.reload', { tab_id: geminiTab });
check(reply.ok && calls.at(-1)?.[0] === 'tabs.reload' && calls.at(-1)?.[1] === geminiTab, `reload: ${JSON.stringify(reply)}`);
// A conversation whose tab was closed opens again at its address, in front, as the terminal's chat.
tabs.delete(geminiTab);
mark = calls.length;
reply = await request('chat.show', { tab_id: geminiTab, url: `${GEMINI}/app/again`, origins: [] });
await settle();
check(reply.ok && reply.result.opened && reply.result.chat_path === '/app/again' &&
  JSON.stringify(created(mark)) === JSON.stringify([adjacent(`${GEMINI}/app/again`, true)]), `reopen: ${JSON.stringify(reply)}`);
check(groupOf(reply.result.tab.id)?.color === 'green', 'the reopened chat has the terminal\'s color');
tabs.delete(reply.result.tab.id);
reply = await request('chat.show', { url: 'https://example.com/x' });
check(!reply.ok && /cannot type into https:\/\/example\.com/.test(reply.error), `no other sites: ${JSON.stringify(reply)}`);
reply = await request('chat.reload', {});
check(!reply.ok && /closed/.test(reply.error), `nothing to reload: ${JSON.stringify(reply)}`);

// ---------------------------------------------------------------------------- another Chrome profile

// The hello names this Chrome profile, the same one each time it connects.
check(hellos.length > 0 && /^[0-9a-f-]{36}$/.test(hellos[0].browser_id) && hellos.every((h) => h.browser_id === hellos[0].browser_id),
  `profile ids: ${JSON.stringify(hellos.map((h) => h.browser_id))}`);
check(!sockets.some((url) => url.includes('takeover')), 'no connection takes a terminal over by itself');
// Another profile took the terminal over: this one names it, in its color, and offers to connect it here.
const socketCount = sockets.length;
busyServer = { folder: 'D:/demo', session: 'demo-1', color: 'green' };
terminal.emit('close', { code: 4004, reason: 'taken' });
await settle();
let status = (await popup({ type: 'wg:get-status' })).status; // opening the popup looks again: still busy
await settle();
status = (await popup({ type: 'wg:get-status' })).status;
check(sockets.length === socketCount, 'busy probes should not create sockets');
check(hellos[0].first_port === 17337, 'hello includes range start');
const busyRow = status.terminals.find((t) => t.port === 17337);
check(busyRow?.busy && busyRow.folder === 'D:/demo' && busyRow.color === 'green' && busyRow.state === 'disconnected' &&
  !busyRow.problem, `a terminal another profile has: ${JSON.stringify(busyRow)}`);
check(/another profile/.test(status.detail), `status: ${status.detail}`);
check(!sockets.at(-1).includes('takeover'), 'looking again does not take it over');
// "Connect here": this profile takes the terminal over. Connections after that do not.
answer = await popup({ type: 'wg:take-over', port: 17337 });
await settle();
check(answer.ok && sockets.at(-1).endsWith('/?takeover=1'), `take over: ${JSON.stringify(answer)} ${sockets.at(-1)}`);
status = (await popup({ type: 'wg:get-status' })).status;
const takenRow = status.terminals.find((t) => t.port === 17337);
check(takenRow?.state === 'connected' && !takenRow.busy, `connected here: ${JSON.stringify(takenRow)}`);
busyServer = null;

await popup({ type: 'wg:set-port', port: 17338 });
await popup({ type: 'wg:get-status' });
await settle();
status = (await popup({ type: 'wg:get-status' })).status;
check(status.defaultFound && status.port === 17338, 'detect excluded default port');
await popup({ type: 'wg:set-port', port: 17337 });
await settle();
status = (await popup({ type: 'wg:get-status' })).status;
check(!status.defaultFound && status.state === 'connected', 'reset restores the connection');

check(!calls.some(([api]) => api === 'windows.create'), 'chat launches must never create a browser window');
// Simulate a suspended worker returning after a same-version edit.
const { createUpdateCheck } = await import('../chrome-extension/src/updates.js');
let reloads = 0;
chrome.runtime.reload = () => { reloads++; };
let working = true;
let waiting = true;
const settings = { busy: () => working, waitingForGemini: async () => waiting };
const update = createUpdateCheck(settings);
const baseline = stored.loadedFiles;
check(Boolean(baseline), 'worker established an update baseline');
revision = 'changed';
await update();
check(!reloads && stored.loadedFiles === baseline, 'active request defers update');
working = false;
await update();
check(!reloads && stored.loadedFiles === baseline, 'Gemini reply defers update');
waiting = false;
revision = '';
await update();
check(!reloads && stored.loadedFiles === baseline, 'empty file leaves previous baseline intact');
revision = 'complete';
await Promise.all([update(), update()]);
await createUpdateCheck(settings)();
check(reloads === 1 && stored.loadedFiles !== baseline, 'one reload across concurrent checks and restart');
console.log(failures.length ? failures.join('\n') : 'passed');
process.exit(0);
