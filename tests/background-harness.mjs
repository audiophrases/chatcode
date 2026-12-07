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
    onActivated: listener(), onUpdated: listener(), onRemoved: { addListener(fn) { onTabRemoved.push(fn); } },
  },
  windows: {
    async create(props) {
      calls.push(['windows.create', props]);
      const tab = addTab({ url: redirects.get(props.url) || props.url, title: 'Chat' });
      return { id: tab.windowId, tabs: [{ ...tab }] };
    },
    async update(id, props) {
      calls.push(['windows.update', id, props]);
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
        calls.push(['deliver', target.tabId, params]);
        const tab = tabs.get(target.tabId);
        if (params.new_chat && params.submit) tab.url = `${CHATGPT}/c/assigned${tab.id}`;
        if (params.submit) watching.set(tab.id, params.delivery_id);
        return [{ documentId: `doc${tab.id}`, result: { submitted: params.submit, chat_path: tab.url } }];
      }
      if (func?.name === 'finishWatch') {
        calls.push(['finish', target.tabId, ...args]);
        return [{ documentId: `doc${target.tabId}`, result: watching.get(target.tabId) === args[0] }];
      }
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
    if (msg.type === 'event') events.push(msg);
  }
  close() {}
};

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

// ---------------------------------------------------------------------------- another chat site, picked in the web UI

const webSend = (params) => request('chat.send', { text: 'hello', url: `${CHATGPT}/`, name: 'ChatGPT',
  selectors: { composer: '#prompt-textarea' }, submit: true, delivery_id: `d${nextRequest}`, ...params });

// Until the terminal picks a chat site, chat.send is refused.
reply = await webSend({ new_chat: true });
check(!reply.ok && /not picked a chat site/.test(reply.error), `before the switch: ${JSON.stringify(reply)}`);

// The terminal switches to ChatGPT: the extension follows its info message.
terminal.emit('message', { data: JSON.stringify({ type: 'info', folder: 'D:/demo', session: 'demo-1', chat_provider: 'web' }) });

// A new ChatGPT chat opens in a minimized window of its own, with the page shim registered for the site first.
mark = calls.length;
reply = await webSend({ new_chat: true });
check(reply.ok && reply.result.submitted, `new ChatGPT chat: ${JSON.stringify(reply)}`);
check(JSON.stringify(created(mark)) === JSON.stringify([{ url: `${CHATGPT}/`, focused: false, state: 'minimized' }]),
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
reply = await webSend({ tab_id: chatTab, chat_path: conversation });
check(reply.ok && created(mark)[0]?.url === conversation && created(mark)[0]?.state === 'minimized',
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
check(!reply.ok && /ChatGPT sent its window to auth\.openai\.com: sign in/.test(reply.error) &&
  !since(mark).some(([api]) => api === 'deliver'), `sign-in page: ${JSON.stringify(reply)}`);
redirects.clear();

// Back to Gemini: chat.send is refused again.
terminal.emit('message', { data: JSON.stringify({ type: 'info', folder: 'D:/demo', session: 'demo-1', chat_provider: 'gemini' }) });
reply = await webSend({ new_chat: true });
check(!reply.ok, 'chat.send after switching back to Gemini');

console.log(failures.length ? failures.join('\n') : 'passed');
process.exit(0);
