// Service worker: keeps a WebSocket open to every chatcode terminal on 127.0.0.1, answers their DOM
// requests, runs the element picker (started from the popup, the keyboard shortcut, or browser_pick), and
// relays messages to and from the chat each terminal picked in its web UI: Gemini (src/neon.js) or another
// chat site (src/web-chat.js), so the user does not copy and paste them.
import {
  BRIDGE_PROTOCOL,
  CHAT_SITES,
  CLOSE_BUSY,
  COLORS,
  CLOSE_PROTOCOL_MISMATCH,
  CLOSE_TAKEN,
  DEFAULT_PORT,
  EXTENSION_HEADER,
  FEATURES,
  MSG,
  PORT_COUNT,
  PROBE_PATH,
  errorMessage,
} from './shared.js';
import { createUpdateCheck } from './updates.js';
import { deliverToChat } from './web-chat.js';

const INSPECTOR_FILE = 'src/inspector.js';
const NEON_FILE = 'src/neon.js';
// Turns an answer on the page into Markdown: loaded before src/neon.js and before deliverToChat (src/web-chat.js).
const MARKDOWN_FILE = 'src/markdown.js';
const PAGE_SHIM_FILE = 'src/neon-page.js'; // keeps a hidden chat page going; the manifest loads it on Gemini
const PAGE_SHIM_ID = 'wg-page-shim'; // its registration for the other chat sites terminals picked
const GEMINI_ORIGIN = 'https://gemini.google.com';
const KEEPALIVE_MS = 20_000; // Chrome keeps a worker alive while WebSocket traffic flows at least every 30 s.
const RECONNECT_ALARM = 'wg-reconnect'; // wakes a suspended worker to look for terminals again
const MAX_RETRY_MS = 10_000;
const MAX_PICK_TIMEOUT_MS = 5 * 60_000;
const EXT_VERSION = chrome.runtime.getManifest().version;

// ---------------------------------------------------------------------------- connections to chatcode

// Each terminal listens on the first free port of PORT_COUNT ports from the first port (stored in the
// popup's settings), so the worker keeps one link per port and connects wherever a terminal listens.
const links = new Map(); // port -> link
let firstPort = DEFAULT_PORT;
let defaultFound = false;
let linksReady = null; // promise that builds `links` from the stored first port

function newLink(port) {
  return {
    port,
    socket: null, // WebSocket while CONNECTING/OPEN; cleared on close
    state: 'disconnected', // 'disconnected' | 'connecting' | 'connected'
    detail: '',
    problem: false, // a refusal worth showing, unlike "nothing listens on this port"
    server: null, // { name, version, provider, folder, session, color } from the terminal's welcome message
    keepAlive: null,
    retryTimer: null,
    retryDelay: 1000,
    opening: null, // in-flight openSocket() promise, so concurrent wake-ups open one socket
    chat: null, // { tabId, path, title, web }: the chat this terminal last typed into (path is a URL when web)
    pendingChat: null, // the delivery to another chat site (src/web-chat.js) waiting for its reply
    held: [], // finished replies that arrived while this link was still opening
    busy: null, // { folder, session, color } of a terminal that works with Chrome in another profile
    takeover: false, // the next connection takes the terminal over from that profile ("Connect here")
  };
}

// This Chrome profile, the same from run to run, so a terminal can tell when another profile took it over.
let browserIdReady = null;
function browserId() {
  browserIdReady ??= (async () => {
    const { browserId: stored } = await chrome.storage.local.get({ browserId: '' });
    if (stored) return stored;
    const made = crypto.randomUUID();
    await chrome.storage.local.set({ browserId: made });
    return made;
  })();
  return browserIdReady;
}

async function buildLinks() {
  const { port } = await chrome.storage.local.get({ port: DEFAULT_PORT });
  const first = Number(port) || DEFAULT_PORT;
  if (links.size && first === firstPort) return;
  for (const link of links.values()) {
    clearTimeout(link.retryTimer);
    const socket = link.socket;
    forgetSocket(link);
    socket?.close(1000, 'port changed');
  }
  links.clear();
  firstPort = first;
  defaultFound = false;
  for (let port = first; port < Math.min(first + PORT_COUNT, 65536); port += 1) links.set(port, newLink(port));
  refreshStatus();
}

function ensureLinks() {
  linksReady ??= buildLinks();
  return linksReady;
}

function isCurrent(link) {
  return links.get(link.port) === link;
}

function connectedLinks() {
  return [...links.values()].filter((link) => link.state === 'connected');
}

function connect(link) {
  if (link.socket || !isCurrent(link)) return Promise.resolve();
  link.opening ??= openSocket(link).finally(() => {
    link.opening = null;
  });
  return link.opening;
}

// `now` drops the back-off, for moments the user is likely to have just started a terminal.
async function connectAll({ now = false } = {}) {
  await ensureLinks();
  await Promise.all(
    [...links.values()].map((link) => {
      if (now && !link.socket) link.retryDelay = 1000;
      return connect(link);
    }),
  );
}

// Ask over plain HTTP whether chatcode is listening. Chrome records every refused WebSocket as an
// error on chrome://extensions, but a refused fetch is silent, so only open the socket once this passes.
// Returns null when it is safe to connect, otherwise { text, problem }: problem marks a refusal to show,
// unlike a port where nothing listens.
async function probe(port, status = {}) {
  const origin = `chrome-extension://${chrome.runtime.id}`;
  let response;
  try {
    response = await fetch(`http://127.0.0.1:${port}${PROBE_PATH}`, {
      cache: 'no-store',
      headers: { [EXTENSION_HEADER]: origin, Accept: 'application/json' },
      signal: AbortSignal.timeout(3000),
    });
  } catch {
    return { text: `chatcode is not running on port ${port}.`, problem: false };
  }
  let body = (await response.text().catch(() => '')).trim();
  if (response.ok && body.startsWith('{')) {
    try {
      const data = JSON.parse(body);
      if (typeof data.protocol === 'string') body = data.protocol;
      if (data.protocol === BRIDGE_PROTOCOL) {
        status.busy = data.busy ? data : null;
        status.preferred = data.preferred;
      }
    } catch { /* an unrelated local server */ }
  }
  if (response.status === 403) {
    return {
      text: `chatcode on port ${port} refused this extension (${origin}). Start it with --bridge-allow-origin ${origin}.`,
      problem: true,
    };
  }
  if (!response.ok || !body.startsWith('win-gemini-bridge/')) {
    // Terminals skip a port another program holds, so only the first port is worth a warning.
    return {
      text: `Port ${port} is used by another program (HTTP ${response.status}). Choose another first port below, and start chatcode with --bridge-port set to it.`,
      problem: port === firstPort,
    };
  }
  if (body !== BRIDGE_PROTOCOL) {
    return { text: `chatcode on port ${port} speaks ${body}, this extension speaks ${BRIDGE_PROTOCOL}. Update whichever is older.`, problem: true };
  }
  return null;
}

async function openSocket(link) {
  clearTimeout(link.retryTimer);
  // Only the connection made for "Connect here" takes the terminal over, never a later retry.
  const takeover = link.takeover;
  link.takeover = false;
  const browser = await browserId();
  const status = {};
  const refused = await probe(link.port, status);
  if (link.socket || !isCurrent(link)) return;
  link.busy = null;
  if (!takeover && status.busy) {
    link.waitedFor = null;
    const { folder, session, color } = status.busy;
    link.busy = { folder: String(folder || ''), session: String(session || ''), color: COLORS[color] ? color : '' };
    setLinkState(link, 'disconnected', 'This terminal works with Chrome in another profile.');
    return;
  }
  // Give the workspace's preferred profile a head start, then recheck ownership.
  if (!takeover && status.preferred && !link.waitedFor) {
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(browser));
    const own = Array.from(new Uint8Array(hash), (v) => v.toString(16).padStart(2, '0')).join('');
    if (own !== status.preferred) {
      link.waitedFor = true;
      await new Promise((resolve) => setTimeout(resolve, 3000));
      if (isCurrent(link)) return openSocket(link);
      return;
    }
  }
  if (link.socket || !isCurrent(link)) return;
  if (refused) {
    link.waitedFor = null;
    setLinkState(link, 'disconnected', refused.text, refused.problem);
    scheduleRetry(link);
    return;
  }
  let socket;
  try {
    socket = new WebSocket(`ws://127.0.0.1:${link.port}/${takeover ? '?takeover=1' : ''}`);
  } catch (err) {
    setLinkState(link, 'disconnected', `Bad bridge address: ${errorMessage(err)}`, true);
    return;
  }
  link.socket = socket;
  setLinkState(link, 'connecting', `Connecting to chatcode on port ${link.port}…`);

  socket.addEventListener('open', () => {
    if (link.socket !== socket) return;
    send(link, {
      type: 'hello',
      protocol: BRIDGE_PROTOCOL,
      extension_version: EXT_VERSION,
      user_agent: navigator.userAgent,
      features: FEATURES,
      browser_id: browser,
      first_port: firstPort,
    });
    link.keepAlive = setInterval(() => send(link, { type: 'ping', t: Date.now() }), KEEPALIVE_MS);
  });
  socket.addEventListener('message', (event) => onSocketMessage(link, socket, event.data));
  socket.addEventListener('close', (event) => onSocketClose(link, socket, event));
}

function onSocketMessage(link, socket, raw) {
  if (link.socket !== socket || typeof raw !== 'string') return;
  let msg;
  try {
    msg = JSON.parse(raw);
  } catch {
    return;
  }
  if (msg?.type === 'welcome') {
    if (msg.protocol !== BRIDGE_PROTOCOL) {
      setLinkState(
        link,
        'disconnected',
        `chatcode on port ${link.port} speaks ${msg.protocol}, this extension speaks ${BRIDGE_PROTOCOL}. Update whichever is older.`,
        true,
      );
      socket.close(CLOSE_PROTOCOL_MISMATCH, 'protocol mismatch');
      return;
    }
    link.server = {
      name: msg.server,
      version: msg.version,
      provider: msg.chat_provider ?? 'gemini',
      uiUrl: String(msg.ui_url ?? ''),
      folder: String(msg.folder ?? ''),
      session: String(msg.session ?? ''),
      color: COLORS[msg.color] ? msg.color : '',
    };
    link.retryDelay = 1000;
    link.waitedFor = null;
    link.busy = null;
    setLinkState(link, 'connected', `Connected to ${msg.server} ${msg.version} on port ${link.port}.`);
    flushHeldReplies(link);
  } else if (msg?.type === 'info' && link.server) {
    // The terminal changed folder ([c]), or the chat picked in its web UI; its session tag stays.
    const before = link.server;
    const provider = msg.chat_provider ?? before.provider;
    const color = COLORS[msg.color] ? msg.color : before.color;
    link.server = { ...before, folder: String(msg.folder ?? before.folder), provider, color,
      uiUrl: String(msg.ui_url ?? before.uiUrl ?? '') };
    if (provider !== before.provider) {
      link.pendingChat = null;
      // Its next message starts a chat on the new site, unless the chat it just linked is on that site already.
      if (link.chat && Boolean(link.chat.web) !== (provider === 'web')) setLinkChat(link, null);
    }
    if (link.chat && (color !== before.color || link.server.folder !== before.folder)) paintTab(link.chat.tabId);
    refreshStatus();
  } else if (msg?.type === 'request') {
    activeRequests++;
    handleRequest(link, msg).finally(() => { activeRequests--; });
  } else if (msg?.type === 'busy') {
    // The terminal works with Chrome in another profile, and says which terminal it is before it closes.
    link.busy = { folder: String(msg.folder ?? ''), session: String(msg.session ?? ''), color: COLORS[msg.color] ? msg.color : '' };
  }
}

function onSocketClose(link, socket, event) {
  if (link.socket !== socket) return;
  const wasConnected = link.state === 'connected';
  const server = link.server;
  forgetSocket(link);
  if (event.code === CLOSE_BUSY || event.code === CLOSE_TAKEN) {
    // The terminal works with Chrome in another profile. The popup offers "Connect here". Retrying right away would
    // only bounce again; the 30 s alarm keeps trying, so this profile connects once the other one lets go.
    if (event.code === CLOSE_TAKEN && server) link.busy = { folder: server.folder, session: server.session, color: server.color };
    link.busy ??= { folder: '', session: '', color: '' }; // a chatcode too old to say which terminal it is
    setLinkState(link, 'disconnected', event.code === CLOSE_TAKEN
      ? 'Chrome in another profile took this terminal over.'
      : 'This terminal works with Chrome in another profile.');
    return;
  }
  if (event.code === CLOSE_PROTOCOL_MISMATCH) {
    if (link.state !== 'disconnected') {
      setLinkState(link, 'disconnected', `Protocol mismatch: ${event.reason || 'update the older side'}.`, true);
    }
    return;
  }
  setLinkState(
    link,
    'disconnected',
    wasConnected
      ? `The terminal on port ${link.port} closed the connection (it may have exited).`
      : `Could not reach chatcode on port ${link.port}.`,
  );
  scheduleRetry(link);
}

function forgetSocket(link) {
  const chatTab = link.chat?.tabId;
  link.socket = null;
  link.server = null;
  link.chat = null;
  if (chatTab !== undefined) paintTab(chatTab); // the terminal has gone: its chat is nobody's now
  link.pendingChat = null;
  link.held = [];
  clearInterval(link.keepAlive);
  if (pick?.origin === 'request' && pick.link === link) cancelPick('chatcode disconnected.');
}

function scheduleRetry(link) {
  clearTimeout(link.retryTimer);
  link.retryTimer = setTimeout(() => connect(link), link.retryDelay);
  link.retryDelay = Math.min(link.retryDelay * 2, MAX_RETRY_MS);
}

function checkDefaultPort() {
  if (links.has(DEFAULT_PORT) || connectedLinks().length) return;
  const first = firstPort;
  probe(DEFAULT_PORT).then((error) => {
    if (first === firstPort) {
      defaultFound = !error;
      refreshStatus();
    }
  });
}

async function setPort(value) {
  const port = Number(value);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('The port must be a whole number from 1 to 65535.');
  await chrome.storage.local.set({ port });
  linksReady = buildLinks();
  await linksReady;
  checkDefaultPort();
  refreshStatus();
  await connectAll({ now: true });
}

function send(link, payload) {
  const socket = link.socket;
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(payload));
  return true;
}

// ---------------------------------------------------------------------------- status: badge + popup

function lastPort() {
  return Math.min(firstPort + PORT_COUNT - 1, 65535);
}

function statusDetail(all, connected) {
  if (connected.length === 1) return connected[0].detail;
  if (connected.length > 1) return 'Each terminal runs only the tool calls from its own chat.';
  if (all.some((link) => link.busy)) return 'chatcode works with Chrome in another profile. Select Connect here to use this one.';
  const refused = all.find((link) => link.problem);
  if (refused) return refused.detail;
  if (all.some((link) => link.state === 'connecting')) return 'Connecting to chatcode…';
  return `chatcode is not running on ports ${firstPort}–${lastPort()}. Start it in a terminal; this reconnects automatically.`;
}

function statusSnapshot() {
  const all = [...links.values()];
  const connected = all.filter((link) => link.state === 'connected');
  return {
    state: connected.length ? 'connected' : all.some((link) => link.state === 'connecting') ? 'connecting' : 'disconnected',
    detail: statusDetail(all, connected),
    port: firstPort,
    defaultFound,
    last_port: lastPort(),
    // The terminals found, plus ports that refused this extension.
    terminals: all
      .filter((link) => link.state !== 'disconnected' || link.problem || link.busy)
      .map((link) => ({
        port: link.port,
        state: link.state,
        detail: link.detail,
        problem: link.problem,
        busy: Boolean(link.busy) && link.state !== 'connected',
        server: link.server ? `${link.server.name} ${link.server.version}` : '',
        folder: link.server?.folder || link.busy?.folder || '',
        session: link.server?.session || link.busy?.session || '',
        color: link.server?.color || link.busy?.color || '',
        chat: link.chat?.title || '',
        chat_tab: link.chat?.tabId ?? null,
      })),
    picking: Boolean(pick),
    version: EXT_VERSION,
  };
}

function setLinkState(link, state, detail, problem = false) {
  // Ports where nothing listens are retried often; only real changes reach the badge and the popup.
  if (link.state === state && link.detail === detail && link.problem === problem) return;
  Object.assign(link, { state, detail, problem });
  refreshStatus();
}

function refreshStatus() {
  const status = statusSnapshot();
  const count = status.terminals.filter((terminal) => terminal.state === 'connected').length;
  setStateBadge(pick ? 'PICK' : count > 1 ? String(count) : count ? 'ON' : '', pick ? '#b45309' : STATE_COLOR,
    `chatcode bridge: ${status.detail}`);
  // Rejects when no popup is open to receive it; that is fine.
  chrome.runtime.sendMessage({ type: MSG.status, status }).catch(() => {});
}

// The badge says what the tab you are looking at is to chatcode. A terminal's chat shows ON in that terminal's color,
// and a chat no terminal uses shows LINK in grey: the popup links it to a terminal. Every other tab shows the
// extension's state, in a color no terminal has: ON (or how many terminals) while connected, PICK while picking an
// element, and ! after an error.
const STATE_COLOR = '#334155';
const UNLINKED_COLOR = '#6b7280';
const stateBadge = { text: '', color: STATE_COLOR, title: 'chatcode bridge' };
const ownBadges = new Set(); // tabs that were given a badge of their own; Chrome forgets them when the tab closes

function setStateBadge(text, color, title) {
  Object.assign(stateBadge, { text, color, title });
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
  chrome.action.setTitle({ title });
  paintBadges();
}

function tabBadge(tab) {
  if (pick || stateBadge.text === '!' || !connectedLinks().length) return null;
  const owner = tabOwner(tab.id);
  if (owner) {
    const color = COLORS[owner.server?.color];
    return color && { text: 'ON', color, title: `chatcode bridge: the chat of the terminal in ${folderName(owner.server.folder)}` };
  }
  if (!chatOrigins().has(originOf(tab.url || ''))) return null;
  return { text: 'LINK', color: UNLINKED_COLOR, title: 'chatcode bridge: no terminal uses this chat. Click to link it to one.' };
}

async function paintBadge(tab) {
  const own = tabBadge(tab);
  if (!own && !ownBadges.has(tab.id)) return; // it shows the extension's state already
  // A tab keeps a badge of its own from then on, set to the extension's state when it has nothing else to show:
  // Chrome cannot put a tab's badge color back to the shared one.
  ownBadges.add(tab.id);
  const { text, color, title } = own || stateBadge;
  try {
    await Promise.all([
      chrome.action.setBadgeText({ tabId: tab.id, text }),
      chrome.action.setBadgeBackgroundColor({ tabId: tab.id, color }),
      chrome.action.setTitle({ tabId: tab.id, title }),
    ]);
  } catch {
    // the tab was closed
  }
}

async function paintBadges() {
  let tabs;
  try {
    tabs = await chrome.tabs.query({});
  } catch {
    return;
  }
  for (const tab of tabs) paintBadge(tab);
}

// Chat titles change as Gemini names a conversation; read them again before the popup shows them.
async function refreshChatTitles() {
  for (const link of links.values()) {
    if (!link.chat) continue;
    try {
      link.chat.title = (await chrome.tabs.get(link.chat.tabId)).title || link.chat.title;
    } catch {
      // the tab was closed; the terminal finds out on its next send
    }
  }
}

function flashBadgeError(message) {
  setStateBadge('!', '#b91c1c', `chatcode bridge: ${message}`);
  setTimeout(refreshStatus, 4000);
}

// ---------------------------------------------------------------------------- requests from chatcode

// Each handler gets the request's parameters and the link of the terminal that asked.
const METHODS = {
  'tabs.list': () => listTabs(),
  'dom.query': (params) => runInTab(params.tab_id, 'query', params),
  'dom.inspect': (params) => runInTab(params.tab_id, 'inspect', params),
  'dom.pick': (params, link) => requestPick(params, link),
  'neon.send': (params, link) => neonSend(params, link),
  'chat.send': (params, link) => webChatSend(params, link),
  'chat.finish': (params, link) => webChatFinish(params, link),
  'chat.retrieve': (params, link) => webChatRetrieve(params, link),
  'chat.tabs': (params, link) => listChatTabs(params, link),
  'chat.link': (params, link) => linkChat(params, link),
  'chat.show': (params, link) => showChat(params, link),
  'chat.reload': (params, link) => reloadChat(params, link),
  'neon.status': (params, link) => neonStatus(link),
};

async function handleRequest(link, { id, method, params }) {
  let reply;
  try {
    const handler = METHODS[method];
    if (!handler) throw new Error(`Unknown bridge method '${method}'.`);
    reply = { type: 'response', id, ok: true, result: await handler(params || {}, link) };
  } catch (err) {
    reply = { type: 'response', id, ok: false, error: errorMessage(err) };
    // A message that could not be typed: the tab it was meant for, which is the terminal's chat all the same.
    if (err?.tab) Object.assign(reply, { tab: err.tab, chat_path: err.chat_path ?? null });
    if (err?.stage) reply.stage = err.stage;
  }
  send(link, reply);
}

function tabSummary(tab) {
  return { id: tab.id, window_id: tab.windowId, title: tab.title || '', url: tab.url || tab.pendingUrl || '' };
}

function isScriptableUrl(url) {
  return /^(https?|file):/i.test(url) && !/^https:\/\/(chromewebstore\.google\.com|chrome\.google\.com\/webstore)/i.test(url);
}

async function listTabs() {
  const [focused] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  const tabs = await chrome.tabs.query({});
  return {
    default_tab_id: focused?.id ?? null,
    tabs: tabs.map((tab) => ({
      ...tabSummary(tab),
      active: tab.active,
      status: tab.status,
      scriptable: isScriptableUrl(tab.url || tab.pendingUrl || ''),
    })),
  };
}

async function resolveTab(tabId) {
  if (tabId !== undefined && tabId !== null) {
    try {
      return await chrome.tabs.get(Number(tabId));
    } catch {
      throw new Error(`No open tab has id ${tabId}. Call browser_tabs to list the open tabs.`);
    }
  }
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (!tab) throw new Error('Chrome has no active tab to inspect.');
  return tab;
}

async function runInTab(tabId, command, params) {
  const tab = await resolveTab(tabId);
  const result = await callInspector(tab, command, params);
  return { tab: tabSummary(tab), ...result };
}

// Inject the inspector (idempotent) into the tab's top frame, then call one of its commands.
async function callInspector(tab, command, params = {}) {
  const target = { tabId: tab.id };
  try {
    await chrome.scripting.executeScript({ target, files: [INSPECTOR_FILE] });
  } catch (err) {
    throw new Error(
      `Cannot inspect tab ${tab.id} (${tab.url || 'unknown URL'}): ${errorMessage(err).replace(/\.?$/, '.')} ` +
        "Chrome blocks extensions on chrome:// pages, the Chrome Web Store and other extensions' pages; " +
        'file:// pages need "Allow access to file URLs" on the extension\'s details page.',
    );
  }
  const [injection] = await chrome.scripting.executeScript({
    target,
    func: (cmd, args) => globalThis.__winGeminiInspector.run(cmd, args),
    args: [command, params],
  });
  const reply = injection?.result;
  if (!reply) throw new Error('The page returned no result (it may have navigated away). Try again.');
  if (!reply.ok) throw new Error(reply.error);
  return reply.result;
}

function stopPickerIn(tabId) {
  chrome.scripting
    .executeScript({ target: { tabId }, func: () => globalThis.__winGeminiInspector?.run('stopPicker', {}) })
    .catch(() => {}); // tab closed or navigated: nothing left to stop
}

// ---------------------------------------------------------------------------- the Gemini chat (src/neon.js)

const MAX_SEND_TIMEOUT_MS = 10 * 60_000;
const HELD_REPLY_TTL_MS = 30_000;

// ---------------------------------------------------------------------------- other chat sites (src/web-chat.js)

function originOf(url) {
  try {
    return new URL(url).origin;
  } catch {
    return '';
  }
}

const withoutHash = (url) => String(url || '').replace(/#.*$/, '');

// Wait until the chat site's page in `tabId` has loaded. `reloading`: it was just told to load its address again,
// so the page there now is the one going away. A site that sends it to another address, such as a sign-in page,
// is reported.
async function waitForChatPage(tabId, origin, site, { reloading = false, timeoutMs = 30_000 } = {}) {
  const deadline = Date.now() + timeoutMs;
  const settled = Date.now() + 3_000; // a load quick enough to finish between two looks is over by then
  for (;;) {
    const tab = await chrome.tabs.get(tabId);
    const url = tab.url || '';
    if (tab.status !== 'complete') reloading = false;
    if (tab.status === 'complete' && !tab.discarded && /^https?:/.test(url) && (!reloading || Date.now() > settled)) {
      if (originOf(url) !== origin) {
        throw new Error(`${site} sent its tab to ${new URL(url).host}: sign in there, then start a new chat.`);
      }
      return tab;
    }
    if (Date.now() > deadline) throw new Error(`${site} did not finish loading in time. Check your connection, then start a new chat.`);
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
}

// src/neon-page.js, which keeps a page going in a minimized window, runs on Gemini from the manifest. Other chat
// sites get it once a terminal picks them: from their next page load, so it is in place before the page's own
// scripts, and in the tab at hand now.
async function keepPageGoing(origin, tabId) {
  try {
    const url = new URL(origin);
    const pattern = `${url.protocol}//${url.hostname}/*`; // any port
    const [current] = await chrome.scripting.getRegisteredContentScripts({ ids: [PAGE_SHIM_ID] });
    if (!current?.matches?.includes(pattern)) {
      const script = { id: PAGE_SHIM_ID, js: [PAGE_SHIM_FILE], runAt: 'document_start', world: 'MAIN',
        matches: [...(current?.matches || []), pattern].slice(-10) };
      await (current ? chrome.scripting.updateContentScripts([script]) : chrome.scripting.registerContentScripts([script]));
    }
  } catch (err) {
    console.warn('chatcode bridge: cannot register the page shim', errorMessage(err));
  }
  if (tabId !== undefined) {
    await chrome.scripting.executeScript({ target: { tabId }, files: [PAGE_SHIM_FILE], world: 'MAIN' }).catch(() => {});
  }
}

// The connected terminal other than `link` that last typed into `tab`, if any.
function webChatOwner(tab, link) {
  for (const other of links.values()) {
    if (other !== link && other.state === 'connected' && other.chat?.web && other.chat.tabId === tab.id) return other;
  }
  return null;
}

// Open beside this terminal's workspace, not beside another terminal's UI or in a new window.
async function openChatTab(url, link, active = false) {
  const tabs = await chrome.tabs.query({});
  const uiOrigin = originOf(link.server?.uiUrl);
  const workspaces = tabs.filter((tab) => uiOrigin &&
    (originOf(tab.url) === uiOrigin || originOf(tab.pendingUrl) === uiOrigin));
  const anchor = workspaces.find((tab) => tab.active) || workspaces[0] ||
    (await chrome.tabs.query({ active: true, lastFocusedWindow: true }))[0];
  if (!anchor) throw new Error('No Chrome tab is open. Open the chatcode web UI in Chrome first.');
  // Inserting before a pinned tab is not allowed, and inserting into a group may join that group.
  const props = { url, windowId: anchor.windowId, active };
  if (Number.isInteger(anchor.index)) props.index = anchor.index + 1;
  return chrome.tabs.create(props);
}

function availableTo(tab, link) {
  const owner = tabOwner(tab.id);
  return !owner || owner === link;
}

async function findChatByUrl(url, link) {
  return (await chrome.tabs.query({})).find((tab) =>
    withoutHash(tab.url || tab.pendingUrl) === withoutHash(url) && availableTo(tab, link));
}

async function openChatSite(url, origin, site, link) {
  const created = await openChatTab(url, link);
  return waitForChatPage(created.id, origin, site);
}

// A new chat uses the linked tab when suitable, or opens beside the workspace.
// A saved conversation is found by address if its previous tab is gone.
async function webChatTab(params, link, url, site) {
  if (params.new_chat) {
    await keepPageGoing(url.origin);
    const reuse = Number.isInteger(params.reuse_tab_id) && params.reuse_tab_id >= 0 ? await chrome.tabs.get(params.reuse_tab_id).catch(() => null) : null;
    if (reuse && originOf(reuse.url) === url.origin && availableTo(reuse, link)) {
      // Load the new-chat address afresh, even where the tab shows it already: some sites keep it for a conversation.
      const reloading = withoutHash(reuse.url) === withoutHash(url.href);
      await chrome.tabs.update(reuse.id, { url: url.href });
      return waitForChatPage(reuse.id, url.origin, site, { reloading });
    }
    return openChatSite(url.href, url.origin, site, link);
  }
  const path = String(params.chat_path || '');
  if (!Number.isInteger(params.tab_id) || originOf(path) !== url.origin) {
    throw new Error(`No ${site} chat is open yet: start a new chat to open one.`);
  }
  // The relay uses -1 to represent a saved conversation whose tab is closed.
  // Chrome rejects negative IDs synchronously, before Promise.catch can handle them.
  const named = params.tab_id >= 0 ? await chrome.tabs.get(params.tab_id).catch(() => null) : null;
  if (named && withoutHash(named.url) === withoutHash(path) && availableTo(named, link)) return named;
  // A new chat moves to an address of its own once its first message is in, perhaps after the terminal last heard.
  const sentFromNewChat = withoutHash(path) === withoutHash(url.href);
  if (named && sentFromNewChat && originOf(named.url) === url.origin && !webChatOwner(named, link)) {
    return named;
  }
  if (sentFromNewChat) throw new Error(`The ${site} chat this terminal was using has been closed: start a new chat.`);
  // The saved conversation may already be open under a different tab ID.
  const moved = await findChatByUrl(path, link);
  if (moved) return moved;
  await keepPageGoing(url.origin);
  return openChatSite(path, url.origin, site, link);
}

async function webChatSend(params, link) {
  let url;
  try {
    url = new URL(params.url);
  } catch {
    url = null;
  }
  if (!url || !['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
    throw new Error('Pick the chat again in chatcode\'s web UI: its address is not an http(s) address.');
  }
  if (link.server?.provider !== 'web') throw new Error("This terminal has not picked a chat site in chatcode's web UI.");
  const site = String(params.name || url.host);
  const images = params.images || [];
  if (images.length && url.origin !== 'https://chatgpt.com') throw new Error('Image uploads require the ChatGPT chat target.');
  const submit = params.submit !== false;
  if (params.new_chat) link.pendingChat = null;
  const found = await webChatTab(params, link, url, site);
  // Memory Saver unloads tabs nobody looks at: keep this one, and load it again if it was unloaded.
  if (found.autoDiscardable !== false) await chrome.tabs.update(found.id, { autoDiscardable: false }).catch(() => {});
  let tab = found;
  if (found.discarded || found.status === 'unloaded') {
    await chrome.tabs.reload(found.id);
    tab = await waitForChatPage(found.id, url.origin, site);
  }
  await keepPageGoing(url.origin, tab.id);
  // As with Gemini, only a draft left for the user to finish brings the chat to the front.
  if (!submit) {
    await chrome.tabs.update(tab.id, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  }
  const delivery = { id: params.delivery_id, tab: tab.id, origin: url.origin, site };
  if (images.length && originOf(tab.url) !== url.origin) throw new Error('The image destination changed.');
  // The answer awaited before this message. Should the page type none of this one ("before-typing"), as while the chat
  // still answers, the page still watches for that answer: its report goes to the terminal as before.
  const earlier = link.pendingChat;
  if (submit) link.pendingChat = delivery;
  try {
    const stuck = `${site} did not answer in time. Chrome may have paused its window to save power: open it once, then send again.`;
    await loadMarkdown(tab.id);
    const [injection] = await withTimeout(chrome.scripting.executeScript({
      target: { tabId: tab.id }, func: deliverToChat,
      args: [{ url: tab.url, text: params.text, selectors: params.selectors || {}, submit, site, images,
        new_chat: Boolean(params.new_chat), delivery_id: delivery.id }],
    }), images.length ? 150_000 : 90_000, stuck);
    if (!injection?.result || injection.result.error) {
      const error = new Error(injection?.result?.error || `${site} returned no result. Try again.`);
      if (injection?.result?.stage) error.stage = injection.result.stage;
      throw error;
    }
    delivery.documentId = injection.documentId;
    const current = await chrome.tabs.get(tab.id);
    setLinkChat(link, { tabId: tab.id, path: injection.result.chat_path, title: current.title || site, web: true });
    refreshStatus();
    return { ...injection.result, tab: tabSummary(current) };
  } catch (error) {
    if (link.pendingChat === delivery) {
      link.pendingChat = error.stage === 'before-typing' && earlier?.tab === delivery.tab ? earlier : null;
    }
    // The tab stays the terminal's chat, in its color, so the user sees which window it is and sending again, or a
    // new chat, uses it again rather than opening another window.
    const current = await chrome.tabs.get(tab.id).catch(() => null);
    if (current && originOf(current.url) === url.origin) {
      setLinkChat(link, { tabId: tab.id, path: current.url, title: current.title || site, web: true });
      refreshStatus();
      Object.assign(error, { tab: tabSummary(current), chat_path: current.url });
    }
    throw error;
  }
}

// Recover a completed answer without submitting the prompt again. Only the linked conversation is eligible.
async function webChatRetrieve(params, link) {
  const chat = link.chat;
  if (link.server?.provider !== 'web' || !chat?.web || chat.tabId !== params.tab_id) {
    throw new Error('This terminal has no matching linked chat.');
  }
  const tab = await chrome.tabs.get(chat.tabId);
  if (webChatOwner(tab, link) || !chat.path || withoutHash(tab.url) !== withoutHash(chat.path)) {
    throw new Error('The linked tab changed conversation. Open the correct conversation first.');
  }
  const pending = link.pendingChat;
  await loadMarkdown(tab.id);
  const [injection] = await withTimeout(chrome.scripting.executeScript({
    target: { tabId: tab.id }, func: deliverToChat,
    args: [{ retrieve: true, text: params.text, selectors: params.selectors || {}, url: tab.url }],
  }), 15000, 'The chat page did not respond. Open its window and try again.');
  const answer = injection?.result;
  if (!answer || answer.error) {
    const error = new Error(answer?.error || 'No answer could be retrieved.');
    if (answer?.in_box) error.stage = 'in-box'; // the message waits unsent in the box: the terminal sends it again
    throw error;
  }
  if (link.pendingChat === pending) link.pendingChat = null;
  return { ...answer, tab: tabSummary(tab), chat_path: tab.url, finished_at: Date.now() };
}

// The Markdown converter, in the chat page's isolated world where deliverToChat runs. Without it the answer still
// comes, as the page's text only.
function loadMarkdown(tabId) {
  return withTimeout(chrome.scripting.executeScript({ target: { tabId }, files: [MARKDOWN_FILE] }), 10_000, 'timed out')
    .catch(() => {});
}

// Runs in the chat page's isolated world: has its watch (src/web-chat.js) report the answer now. False if no watch
// runs for the delivery, as after the page reloaded.
function finishWatch(deliveryId) {
  if (globalThis.__webAIChatWatching !== deliveryId) return false;
  globalThis.__webAIChatFinish = deliveryId;
  return true;
}

// "Use the answer so far": the page's watch (src/web-chat.js) reports the answer it shows now, without waiting for it
// to look finished. The report comes as the usual chat_reply event.
async function webChatFinish(params, link) {
  const pending = link.pendingChat;
  if (!pending || pending.id !== params.delivery_id) throw new Error('This chat is not waiting for an answer.');
  const stopped = `chatcode is no longer watching the ${pending.site} page: it may have reloaded.`;
  let injection;
  try {
    [injection] = await withTimeout(chrome.scripting.executeScript({
      target: { tabId: pending.tab }, func: finishWatch, args: [pending.id],
    }), 10_000, `The ${pending.site} page did not respond.`);
  } catch (error) {
    if (link.pendingChat === pending) link.pendingChat = null;
    throw new Error(`${stopped} (${errorMessage(error)})`);
  }
  if (injection?.result !== true || injection.documentId !== pending.documentId) {
    if (link.pendingChat === pending) link.pendingChat = null;
    throw new Error(stopped);
  }
  return { finishing: true };
}

function isGeminiUrl(url) {
  return typeof url === 'string' && url.startsWith(`${GEMINI_ORIGIN}/`);
}

function chatPath(url) {
  try {
    return new URL(url).pathname;
  } catch {
    return '';
  }
}

// A blank new chat: /app, or /u/<n>/app for a second signed-in account.
function isNewChatPath(path) {
  return /^(\/u\/\d+)?\/app\/?$/.test(path);
}

// A new chat gets its own path (/app -> /app/<id>) once its first message is sent.
function sameChat(expected, actual) {
  if (expected === actual) return true;
  return isNewChatPath(expected) && actual.startsWith(`${expected.replace(/\/$/, '')}/`);
}

async function geminiTabs() {
  const tabs = await chrome.tabs.query({ url: `${GEMINI_ORIGIN}/*` });
  return tabs.sort((a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0));
}

function withTimeout(promise, ms, message) {
  let timer;
  const expired = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(message)), ms);
  });
  return Promise.race([promise, expired]).finally(() => clearTimeout(timer));
}

// Inject the Gemini content script (idempotent; the manifest usually has already) and call one command.
// A page Chrome has frozen to save power answers nothing, so the call gives up after `timeoutMs`.
async function callNeon(tab, command, params = {}, timeoutMs = 10_000) {
  const target = { tabId: tab.id };
  const stuck = 'The Gemini tab did not answer in time. Chrome may have paused it to save power: ' +
    'open its window once, then send again.';
  try {
    await withTimeout(chrome.scripting.executeScript({ target, files: [MARKDOWN_FILE, NEON_FILE] }), 10_000, stuck);
  } catch (err) {
    throw new Error(`Cannot reach the Gemini tab ${tab.id}: ${errorMessage(err)}`);
  }
  const [injection] = await withTimeout(chrome.scripting.executeScript({
    target,
    func: (cmd, args) => globalThis.__winGeminiNeon?.run(cmd, args),
    args: [command, params],
  }), timeoutMs, stuck);
  const reply = injection?.result;
  if (!reply) throw new Error('The Gemini tab returned no result (it may have navigated away). Try again.');
  // The stage a failed send reached, such as "attachments" (the box is empty again), goes back to the terminal.
  if (!reply.ok) throw Object.assign(new Error(reply.error), reply.stage ? { stage: reply.stage } : {});
  return reply.result;
}

async function waitForTabLoaded(tabId, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const tab = await chrome.tabs.get(tabId);
    if (tab.status === 'complete' && isGeminiUrl(tab.url)) return tab;
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error('The Gemini tab did not finish loading in time. Check your connection and that Chrome is signed in to Gemini.');
}

// Open a Gemini chat beside the workspace, loaded and ready for neon.js.
async function openGeminiChat(path, link) {
  const created = await openChatTab(`${GEMINI_ORIGIN}${path}`, link);
  return waitForTabLoaded(created.id, 30_000);
}

// Memory Saver unloads tabs nobody looks at, and a minimized relay chat is one: keep it loaded, and reload
// one that was unloaded before typing into it.
async function keepLoaded(tab) {
  if (tab.autoDiscardable !== false) await chrome.tabs.update(tab.id, { autoDiscardable: false }).catch(() => {});
  if (!tab.discarded && tab.status !== 'unloaded') return tab;
  await chrome.tabs.reload(tab.id);
  return waitForTabLoaded(tab.id, 30_000);
}

// The connected terminal other than `link` whose relay chat `tab` shows, if any.
function chatOwner(tab, link) {
  for (const other of links.values()) {
    if (other !== link && other.state === 'connected' && other.chat?.tabId === tab.id &&
        sameChat(other.chat.path, chatPath(tab.url))) return other;
  }
  return null;
}


// Where a message from a terminal goes: the relay chat it names, a new chat, or else the Gemini tab the
// user looked at last. Chats that other terminals use are never picked for it.
//
// A new relay chat opens in a background tab beside the workspace.
// src/neon-page.js keeps Gemini updating while its tab is hidden.
async function neonTargetTab({ tab_id: tabId, chat_path: expectedPath, new_chat: newChat }, link) {
  const tabs = await geminiTabs();
  if (newChat) {
    for (const tab of tabs) {
      if (tab.status === 'complete' && isNewChatPath(chatPath(tab.url)) && tabOwner(tab.id) === link) return tab;
    }
    // Keep the account of the Gemini tab used last (…/u/1/app for a second signed-in account).
    const prefix = tabs.length ? chatPath(tabs[0].url).match(/^\/u\/\d+/)?.[0] || '' : '';
    return openGeminiChat(`${prefix}/app`, link);
  }
  if (tabId !== undefined && tabId !== null) {
    const named = tabs.find((tab) => tab.id === Number(tabId));
    if (named && availableTo(named, link) && (!expectedPath || sameChat(expectedPath, chatPath(named.url)))) return named;
    // The chat may now be open in another tab. A blank /app path names no conversation and would match any.
    const moved = expectedPath && !isNewChatPath(expectedPath) &&
      tabs.find((tab) => availableTo(tab, link) && sameChat(expectedPath, chatPath(tab.url)));
    if (moved) return moved;
    // Its window was closed, or its tab went to another chat: open the conversation again at its address.
    if (expectedPath && !isNewChatPath(expectedPath) && expectedPath.startsWith('/')) {
      return openGeminiChat(expectedPath, link);
    }
    throw new Error(
      named
        ? 'The Gemini tab this terminal was using now shows a different chat.'
        : 'The Gemini tab this terminal was using has been closed or has left Gemini.',
    );
  }
  if (!tabs.length) throw new Error(`No Gemini tab is open. Open ${GEMINI_ORIGIN}/app in Chrome.`);
  const free = tabs.filter((tab) => !chatOwner(tab, link));
  if (!free.length) {
    throw new Error('Every open Gemini tab shows the chat of another chatcode terminal. Press [b] in this terminal to start a new chat.');
  }
  const [focused] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  return free.find((tab) => tab.id === focused?.id) || free[0];
}

async function neonSend(params, link) {
  const submit = params.submit !== false;
  const timeoutMs = Math.min(Math.max(Number(params.timeout_ms) || 120_000, 5_000), MAX_SEND_TIMEOUT_MS);
  const tab = await keepLoaded(await neonTargetTab(params, link));
  // A message is typed in the background and the tab the user is on stays in front (see neonTargetTab).
  // Only text left in the box for the user to finish brings the chat forward, restoring a minimized window.
  if (!submit) {
    await chrome.tabs.update(tab.id, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  }
  let result;
  try {
    result = await callNeon(tab, 'send', {
      text: String(params.text ?? ''), images: params.images || [], submit, timeout_ms: timeoutMs,
      chat_path: chatPath(tab.url),
    }, timeoutMs + 10_000);
  } catch (error) {
    // As on other chat sites (see webChatSend): the tab stays the terminal's chat, and the terminal hears which it is.
    const current = await chrome.tabs.get(tab.id).catch(() => null);
    if (current && isGeminiUrl(current.url)) {
      setLinkChat(link, { tabId: tab.id, path: chatPath(current.url), title: current.title || '' });
      Object.assign(error, { tab: tabSummary(current), chat_path: chatPath(current.url) });
    }
    throw error;
  }
  const current = await chrome.tabs.get(tab.id);
  // A new chat's own address, if Gemini has assigned it by now. It often does so only once it starts to answer:
  // forwardReply then picks it up.
  let path = String(result?.chat_path || chatPath(current.url));
  if (isNewChatPath(path) && sameChat(path, chatPath(current.url))) path = chatPath(current.url);
  // This chat is now the terminal's: other terminals' messages go elsewhere, and the popup names it.
  setLinkChat(link, { tabId: tab.id, path, title: current.title || '' });
  refreshStatus();
  return { tab: tabSummary(current), ...result, chat_path: path };
}

async function neonStatus(link) {
  const tabs = [];
  for (const tab of await geminiTabs()) {
    let page;
    try {
      page = await callNeon(tab, 'status');
    } catch (err) {
      page = { error: errorMessage(err) };
    }
    const owner = chatOwner(tab, link);
    const usedBy = owner ? { in_use_by: owner.server?.folder || `port ${owner.port}` } : {};
    tabs.push({ ...tabSummary(tab), active: tab.active, ...page, ...usedBy });
  }
  return { tabs };
}

// Every terminal hears every relay reply; each one keeps only replies tagged for it or from its own chat.
function forwardReply(tab, reply) {
  const data = {
    tab: tabSummary(tab),
    turn_id: reply?.turn_id ?? null,
    chat_path: String(reply?.chat_path ?? ''),
    text: String(reply?.text ?? ''),
    code_blocks: Array.isArray(reply?.code_blocks) ? reply.code_blocks : [],
    ...(Array.isArray(reply?.visuals) ? { visuals: reply.visuals } : {}),
    markdown: typeof reply?.markdown === 'string' ? reply.markdown : '',
    prompt_is_relay: Boolean(reply?.prompt_is_relay),
    answered_send: Boolean(reply?.answered_send),
    finished_at: Date.now(),
  };
  for (const link of links.values()) {
    // A new relay chat (/app) has its own address by the time Gemini answers: follow it, since /app alone
    // would match every chat when telling which tabs belong to which terminal.
    if (link.chat?.tabId === tab.id && data.chat_path && sameChat(link.chat.path, data.chat_path)) {
      link.chat.path = data.chat_path;
    }
  }
  // The terminal whose chat this is: the others leave its replies alone.
  data.owner_session = chatOwner(tab, null)?.server?.session || '';
  for (const link of links.values()) {
    if (link.state === 'connected') {
      if (link.server?.provider === 'gemini') send(link, { type: 'event', event: 'neon_reply', data });
    } else if (link.socket || link.opening) {
      // Hold it only across a reconnect in progress; with no terminal on this port there is no one to tell.
      link.held.push(data);
      link.held.splice(0, Math.max(0, link.held.length - 5));
    }
  }
}

function flushHeldReplies(link) {
  for (const data of link.held.splice(0)) {
    if (link.server?.provider === 'gemini' && Date.now() - data.finished_at <= HELD_REPLY_TTL_MS) {
      send(link, { type: 'event', event: 'neon_reply', data });
    }
  }
}

// Tabs that were open before the extension was installed or reloaded get the content script now.
async function injectNeonIntoOpenTabs() {
  for (const tab of await geminiTabs()) {
    chrome.scripting.executeScript({ target: { tabId: tab.id }, files: [MARKDOWN_FILE, NEON_FILE] }).catch(() => {});
  }
}

// ---------------------------------------------------------------------------- linked chats, in the terminal's color

// Each terminal has a color (src/win_gemini_cli/sessions.py). Its chat tab joins a tab group of that color, named
// after the terminal's folder, and the chat page gets a stripe of that color across its top, so the user can see
// which chat works for which terminal. A chat no terminal uses has neither.
const GROUP_PREFIX = '>_';
const MARK_ID = 'chatcode-link-mark';

function folderName(folder) {
  return String(folder || '').split(/[\\/]/).filter(Boolean).at(-1) || 'chatcode';
}

function tabGroupTitle(folder) {
  return GROUP_PREFIX + folderName(folder).slice(0, 4);
}

// The connected terminal whose chat `tabId` shows, if any.
function tabOwner(tabId) {
  return [...links.values()].find((link) => link.state === 'connected' && link.server && link.chat?.tabId === tabId) || null;
}

// Make `chat` the terminal's chat, in its color. A terminal whose chat that tab was hears that it no longer is.
function setLinkChat(link, chat) {
  const before = link.chat?.tabId;
  if (chat) {
    for (const other of links.values()) {
      if (other === link || other.chat?.tabId !== chat.tabId) continue;
      other.chat = null;
      send(other, { type: 'event', event: 'chat_unlinked', data: { tab: { id: chat.tabId }, reason: 'taken',
        by: { session: link.server?.session || '', folder: link.server?.folder || '', color: link.server?.color || '' } } });
    }
  }
  link.chat = chat;
  if (before !== undefined && before !== chat?.tabId) paintTab(before);
  if (chat) paintTab(chat.tabId);
  refreshStatus();
}

// Runs in the chat page (isolated world): a stripe in the terminal's color across the top, naming it, or none.
// It takes no clicks, and the page's own styles cannot reach it.
function markChatPage(id, mark) {
  document.getElementById(id)?.remove();
  if (!mark) return true;
  const host = document.createElement('div');
  host.id = id;
  host.style.cssText = 'all: initial; position: fixed; top: 0; left: 0; width: 0; height: 0; z-index: 2147483647; pointer-events: none';
  const root = host.attachShadow({ mode: 'closed' });
  const bar = document.createElement('div');
  bar.style.cssText = `position: fixed; top: 0; left: 0; right: 0; height: 3px; background: ${mark.color}; pointer-events: none`;
  const name = document.createElement('div');
  name.style.cssText = `position: fixed; top: 3px; left: 50%; transform: translateX(-50%); background: ${mark.color}; ` +
    'color: #fff; font: 600 11px/1.7 system-ui, sans-serif; padding: 0 10px 1px; border-radius: 0 0 7px 7px; ' +
    'white-space: nowrap; pointer-events: none; box-shadow: 0 1px 3px rgba(0,0,0,.25); opacity: .95';
  name.textContent = `\u25cf ${mark.label}`;
  root.append(bar, name);
  document.documentElement.append(host);
  return true;
}

// Show `tabId` in the color of the terminal whose chat it is, or take the colors away if it is nobody's.
async function paintTab(tabId) {
  let tab;
  try {
    tab = await chrome.tabs.get(tabId);
  } catch {
    return; // closed
  }
  paintBadge(tab);
  const owner = tabOwner(tabId);
  const color = owner && COLORS[owner.server.color] ? owner.server.color : '';
  const name = owner ? folderName(owner.server.folder) : '';
  const groupTitle = owner ? tabGroupTitle(owner.server.folder) : '';
  try {
    const group = tab.groupId >= 0 ? await chrome.tabGroups.get(tab.groupId) : null;
    const ours = Boolean(group?.title?.startsWith(GROUP_PREFIX));
    if (color && !group) {
      const groupId = await chrome.tabs.group({ tabIds: tabId, createProperties: { windowId: tab.windowId } });
      await chrome.tabGroups.update(groupId, { color, title: groupTitle });
    } else if (color && ours) {
      await chrome.tabGroups.update(group.id, { color, title: groupTitle });
    } else if (!color && ours) {
      await chrome.tabs.ungroup(tabId);
    }
    // A group the user made is left as it is: the stripe on the page still shows the color.
  } catch (err) {
    console.warn('chatcode bridge: cannot color the chat tab', errorMessage(err));
  }
  if (!isScriptableUrl(tab.url || '') || tab.discarded) return;
  const mark = color ? { color: COLORS[color], label: `chatcode \u00b7 ${name}` } : null;
  await chrome.scripting.executeScript({ target: { tabId }, func: markChatPage, args: [MARK_ID, mark] }).catch(() => {});
}

// After the extension was reloaded or Chrome restarted, no terminal has a chat yet: take away the colors left on
// tabs. Each terminal claims its chat again once it connects.
async function clearStaleMarks() {
  try {
    for (const group of await chrome.tabGroups.query({})) {
      if (!group.title?.startsWith(GROUP_PREFIX)) continue;
      for (const tab of await chrome.tabs.query({ groupId: group.id })) {
        if (!tabOwner(tab.id)) paintTab(tab.id);
      }
    }
  } catch (err) {
    console.warn('chatcode bridge: cannot clear old chat colors', errorMessage(err));
  }
}

// The chat sites the extension knows, and the other websites terminals picked (`extra`), as origins.
function chatOrigins(extra) {
  return new Set([...Object.values(CHAT_SITES), ...(Array.isArray(extra) ? extra : []).map(originOf)].filter(Boolean));
}

// Runs in a chat page: the session tag chatcode's messages there carry last, or null. It says which terminal (or
// which folder, in an earlier run) the conversation was set up for.
function readSessionTag() {
  const text = document.body?.innerText || '';
  let last = null;
  for (const match of text.matchAll(/"session"\s*:\s*"([A-Za-z0-9][\w.-]{0,63})"|\|\s*session:\s*([A-Za-z0-9][\w.-]{0,63})/g)) {
    last = match[1] || match[2];
  }
  return last;
}

// chat.tabs: the tabs open on a chat site, whose terminal each one is, and the session tag its page shows.
async function listChatTabs(params) {
  const origins = chatOrigins(params.origins);
  const found = (await chrome.tabs.query({})).filter((tab) => origins.has(originOf(tab.url || '')) &&
    (!Number.isInteger(params.tab_id) || tab.id === params.tab_id));
  return {
    tabs: await Promise.all(found.map(async (tab) => {
      const owner = tabOwner(tab.id);
      let tag = null;
      if (!tab.discarded && tab.status !== 'unloaded') {
        try {
          const [injection] = await withTimeout(
            chrome.scripting.executeScript({ target: { tabId: tab.id }, func: readSessionTag }), 3000, 'no answer');
          tag = typeof injection?.result === 'string' ? injection.result : null;
        } catch {
          tag = null; // a frozen or unloaded page: its tag is unknown
        }
      }
      return {
        ...tabSummary(tab), active: tab.active,
        owner: owner ? { session: owner.server.session, folder: owner.server.folder, color: owner.server.color, port: owner.port } : null,
        session_tag: tag,
      };
    })),
  };
}

// chat.link: make the conversation in a tab the terminal's chat, as if the terminal had opened it. With chat_path,
// only while the tab still shows that conversation (a terminal claiming its chat again after reconnecting).
async function linkChat(params, link) {
  const tab = await chrome.tabs.get(Number(params.tab_id)).catch(() => null);
  if (!tab) throw new Error('That chat tab has been closed.');
  const url = tab.url || '';
  if (!chatOrigins(params.origins).has(originOf(url))) {
    throw new Error(`chatcode cannot type into ${originOf(url) || 'that page'}.`);
  }
  const web = !isGeminiUrl(url);
  // The conversation's address: its path on Gemini, its whole address elsewhere (see webChatTab).
  const path = web ? url : chatPath(url);
  if (params.chat_path && !(web ? withoutHash(path) === withoutHash(params.chat_path) : sameChat(params.chat_path, path))) {
    throw new Error('That tab shows another conversation now.');
  }
  if (tab.autoDiscardable !== false) await chrome.tabs.update(tab.id, { autoDiscardable: false }).catch(() => {});
  if (web) await keepPageGoing(originOf(url), tab.id);
  setLinkChat(link, { tabId: tab.id, path, title: tab.title || '', ...(web ? { web: true } : {}) });
  return { tab: tabSummary(tab), chat_path: path };
}

// The terminal's chat tab: the one it names, else the one the extension knows as its chat. Null if both are closed.
async function terminalChatTab(params, link) {
  for (const id of [params.tab_id, link.chat?.tabId]) {
    if (!Number.isInteger(id) || id < 0) continue;
    const tab = await chrome.tabs.get(id).catch(() => null);
    if (tab) return tab;
  }
  return null;
}

// chat.show: bring the terminal's chat to the front, so the user can see what it shows. Its window, usually
// minimized, is restored; chatcode goes on typing there. A conversation whose tab was closed opens again at its
// address (`url`), in a window of its own.
async function showChat(params, link) {
  const tab = await terminalChatTab(params, link);
  if (tab) {
    const win = await chrome.windows.get(tab.windowId).catch(() => null);
    await chrome.windows.update(tab.windowId, win?.state === 'minimized' ? { focused: true, state: 'normal' } : { focused: true });
    await chrome.tabs.update(tab.id, { active: true });
    return { tab: tabSummary(tab), opened: false };
  }
  const url = String(params.url || '');
  if (!url) throw new Error('The chat window has been closed. Start a new chat.');
  if (!chatOrigins(params.origins).has(originOf(url))) throw new Error(`chatcode cannot type into ${originOf(url) || 'that page'}.`);
  const existing = await findChatByUrl(url, link);
  const opened = existing || await openChatTab(url, link, true);
  const win = await chrome.windows.get(opened.windowId).catch(() => null);
  await chrome.windows.update(opened.windowId, win?.state === 'minimized' ? { focused: true, state: 'normal' } : { focused: true });
  await chrome.tabs.update(opened.id, { active: true });
  const web = !isGeminiUrl(url);
  if (web) await keepPageGoing(originOf(url), opened.id);
  await chrome.tabs.update(opened.id, { autoDiscardable: false }).catch(() => {});
  const path = web ? url : chatPath(url);
  setLinkChat(link, { tabId: opened.id, path, title: opened.title || '', ...(web ? { web: true } : {}) });
  return { tab: tabSummary(opened), chat_path: path, opened: !existing };
}

// chat.reload: load the chat's page again, as when it no longer responds. An answer it was writing is not watched
// after that.
async function reloadChat(params, link) {
  const tab = await terminalChatTab(params, link);
  if (!tab) throw new Error('The chat window has been closed. Start a new chat.');
  if (link.pendingChat?.tab === tab.id) link.pendingChat = null;
  await chrome.tabs.reload(tab.id);
  return { tab: tabSummary(tab) };
}

// The tab the user looks at, when it shows a chat site the extension knows.
async function activeChatTab() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  const origin = originOf(tab?.url || '');
  const site = Object.keys(CHAT_SITES).find((key) => CHAT_SITES[key] === origin);
  if (!tab || !site) return null;
  return { ...tabSummary(tab), site, owner_port: tabOwner(tab.id)?.port ?? null };
}

// ---------------------------------------------------------------------------- element picker

// At most one pick session. origin 'request' = browser_pick from a terminal (its link answers the request),
// 'user' = popup or shortcut (every terminal hears about the pick).
// The session follows the user across tab switches until they click, press Esc, or it times out.
let pick = null; // { origin, link, tabId, timer, armError, settle: { resolve, reject } }

async function beginPick({ origin, tabId, timeoutMs, link = null }) {
  const tab = await resolveTab(tabId);
  if (tabId !== undefined && tabId !== null) {
    await chrome.tabs.update(tab.id, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  }
  cancelPick('Replaced by a newer pick request.');

  const session = { origin, link, tabId: null, timer: null, armError: null, settle: null };
  const done = new Promise((resolve, reject) => {
    session.settle = { resolve, reject };
  });
  done.catch(() => {}); // user sessions never await it
  pick = session;
  if (timeoutMs) {
    session.timer = setTimeout(() => {
      if (pick !== session) return;
      const hint = session.armError ? ` The active tab could not be used: ${session.armError}` : '';
      cancelPick(`No element was picked within ${Math.round(timeoutMs / 1000)} s.${hint}`);
    }, timeoutMs);
  }
  refreshStatus();
  const armed = await armPicker(tab);
  return { session, done, armed };
}

async function armPicker(tab) {
  const session = pick;
  if (!session) return false;
  try {
    await callInspector(tab, 'startPicker', { origin: session.origin });
  } catch (err) {
    if (pick === session) session.armError = errorMessage(err);
    return false;
  }
  if (pick !== session) {
    stopPickerIn(tab.id); // superseded while injecting
    return false;
  }
  session.tabId = tab.id;
  session.armError = null;
  return true;
}

async function beginUserPick() {
  const { session, armed } = await beginPick({ origin: 'user' });
  if (!armed) {
    const reason = session.armError || 'This tab cannot be inspected.';
    cancelPick(reason);
    throw new Error(reason);
  }
}

async function requestPick(params, link) {
  const timeoutMs = Math.min(Math.max(Number(params.timeout_ms) || 90_000, 5_000), MAX_PICK_TIMEOUT_MS);
  // If the active tab cannot be scripted, keep waiting: the user may switch to the tab they mean.
  const { done } = await beginPick({ origin: 'request', tabId: params.tab_id, timeoutMs, link });
  return done;
}

function cancelPick(reason) {
  const session = pick;
  if (!session) return;
  pick = null;
  clearTimeout(session.timer);
  if (session.tabId !== null) stopPickerIn(session.tabId);
  session.settle.reject(new Error(reason));
  refreshStatus();
}

function finishPick(tab, element) {
  const session = pick;
  const result = { tab: tabSummary(tab), element };
  if (session) {
    pick = null;
    clearTimeout(session.timer);
    if (session.tabId !== null && session.tabId !== tab.id) stopPickerIn(session.tabId);
  }
  refreshStatus();
  if (session?.origin === 'request') {
    session.settle.resolve(result); // becomes the browser_pick tool result
    rememberPick(result, true);
    return;
  }
  // A user pick (or one that outlived a worker restart): push it to the terminals as an event. Each
  // shows it, and [e] in the one the user means hands it to that terminal's chat.
  session?.settle.resolve(result);
  deliverUserPick(result);
}

function deliverUserPick(result) {
  let sent = false;
  for (const link of connectedLinks()) {
    if (send(link, { type: 'event', event: 'element_picked', data: result })) sent = true;
  }
  rememberPick(result, sent);
  return sent;
}

async function rememberPick(result, sent) {
  await chrome.storage.session.set({ lastPicked: { ...result, picked_at: Date.now(), sent } });
}

async function resendLastPick() {
  const { lastPicked } = await chrome.storage.session.get('lastPicked');
  if (!lastPicked) throw new Error('Nothing has been picked yet.');
  if (!connectedLinks().length) throw new Error('chatcode is not connected.');
  const { tab, element } = lastPicked;
  if (!deliverUserPick({ tab, element })) throw new Error('Sending failed; chatcode may have just disconnected.');
}

// Follow the user to whichever tab they activate, and re-arm after the page navigates.
chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  const session = pick;
  if (!session || session.tabId === tabId) return;
  if (session.tabId !== null) stopPickerIn(session.tabId);
  session.tabId = null;
  try {
    await armPicker(await chrome.tabs.get(tabId));
  } catch {
    // tab closed while switching
  }
});

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (pick && pick.tabId === tabId && info.status === 'complete') armPicker(tab);
  // A page that loaded again has lost its stripe: a terminal's chat gets it back.
  if (info.status === 'complete' && tabOwner(tabId)) paintTab(tabId);
  // A tab that went to a chat site, or left one, shows LINK or the extension's state.
  if (info.url) paintBadge(tab);
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (pick && pick.tabId === tabId) pick.tabId = null;
  ownBadges.delete(tabId);
  // A chat site closed while it answered: its terminal should not wait for a reply that cannot come.
  for (const link of links.values()) {
    const pending = link.pendingChat;
    if (pending?.tab !== tabId) continue;
    link.pendingChat = null;
    send(link, { type: 'event', event: 'chat_reply', data: {
      tab: { id: tabId, title: '', url: '' }, chat_path: '', delivery_id: pending.id, finished_at: Date.now(),
      error: `The ${pending.site} tab was closed before it answered.`,
    } });
  }
});

// ---------------------------------------------------------------------------- messages, commands, wake-ups

const POPUP_HANDLERS = {
  [MSG.getStatus]: async () => {
    await ensureLinks();
    connectAll({ now: true }); // opening the popup is a good moment to look for terminals
    checkDefaultPort();
    await refreshChatTitles();
    const shortcut = (await chrome.commands.getAll()).find((c) => c.name === 'pick-element')?.shortcut || '';
    return { status: statusSnapshot(), shortcut };
  },
  [MSG.startPick]: async () => {
    await beginUserPick();
    return {};
  },
  [MSG.sendPicked]: async () => {
    await resendLastPick();
    return {};
  },
  [MSG.reconnect]: async () => {
    await connectAll({ now: true });
    return {};
  },
  [MSG.setPort]: async (msg) => {
    await setPort(msg.port);
    return {};
  },
  // The chat site tab the popup was opened on, and the terminal whose chat it is.
  [MSG.activeChat]: async () => ({ chat: await activeChatTab() }),
  [MSG.takeOver]: async (msg) => {
    const link = links.get(Number(msg.port));
    if (!link) throw new Error('That terminal is no longer listed.');
    if (link.state === 'connected') return {};
    // A look already under way, as opening the popup starts one, would only be refused: drop it, then connect anew.
    await link.opening;
    if (link.socket && link.state !== 'connected') {
      const socket = link.socket;
      forgetSocket(link);
      socket.close(1000, 'taking the terminal over');
    }
    link.takeover = true;
    link.retryDelay = 1000;
    try {
      await connect(link);
    } finally {
      link.takeover = false; // only this connection, even if it could not start
    }
    return {};
  },
  [MSG.linkTab]: async (msg) => {
    const link = links.get(Number(msg.port));
    if (!link || link.state !== 'connected') throw new Error('That terminal is no longer connected.');
    if (!link.server?.color) throw new Error('Update chatcode in that terminal to link chats from here.');
    const tab = await activeChatTab();
    if (!tab) throw new Error('This tab does not show a chat site chatcode knows.');
    const result = await linkChat({ tab_id: tab.id }, link);
    send(link, { type: 'event', event: 'chat_linked', data: result });
    return {};
  },
};

// The one terminal whose delivery a chat page's report is about: its page, its document, its delivery.
function linkWaitingFor(msg, sender) {
  return [...links.values()].find((candidate) => {
    const pending = candidate.pendingChat;
    return candidate.server?.provider === 'web' && pending && sender.frameId === 0 &&
      msg.delivery_id === pending.id && sender.tab?.id === pending.tab &&
      sender.origin === pending.origin && sender.documentId === pending.documentId &&
      msg.chat_path === sender.tab.url;
  });
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id) return undefined;
  if (msg?.type === MSG.picked && sender.tab) {
    finishPick(sender.tab, msg.element);
    return undefined;
  }
  if (msg?.type === MSG.pickCancelled && sender.tab) {
    if (pick && pick.tabId === sender.tab.id) cancelPick('The user cancelled the picker (Esc).');
    return undefined;
  }
  if (msg?.type === MSG.neonReply && sender.tab && isGeminiUrl(sender.tab.url)) {
    forwardReply(sender.tab, msg.reply);
    return undefined;
  }
  if (msg?.type === 'wg:chat-progress') {
    // What the chat page sees while it waits for the answer, for the terminal's chat view.
    const link = linkWaitingFor(msg, sender);
    if (link) {
      send(link, { type: 'event', event: 'chat_progress', data: {
        tab: tabSummary(sender.tab), chat_path: msg.chat_path, delivery_id: msg.delivery_id,
        ...(Array.isArray(msg.visuals) ? { visuals: msg.visuals } : {}),
        chars: Math.max(0, Number(msg.chars) || 0), busy: msg.busy === true, guessed: msg.guessed === true,
        // The answer so far, when it changed since the last report.
        ...(typeof msg.text === 'string' ? { text: msg.text, code_blocks: Array.isArray(msg.code_blocks) ? msg.code_blocks : [],
          markdown: typeof msg.markdown === 'string' ? msg.markdown : '' } : {}),
      } });
    }
    return undefined;
  }
  if (msg?.type === 'wg:chat-recheck') {
    // The page lost sight of the message and looked again (src/web-chat.js): what it saw, for the terminal's log.
    const link = linkWaitingFor(msg, sender);
    if (link) {
      const look = (seen) => ({ prompt: seen?.prompt === true, reply: seen?.reply === true, here: seen?.here === true,
        busy: seen?.busy === true, in_box: seen?.in_box === true, turns: Math.max(0, Math.trunc(Number(seen?.turns)) || 0) });
      send(link, { type: 'event', event: 'chat_recheck', data: {
        tab: tabSummary(sender.tab), chat_path: msg.chat_path, delivery_id: msg.delivery_id,
        outcome: msg.outcome === 'resumed' ? 'resumed' : 'paused', hidden: msg.hidden === true, scrolled: msg.scrolled === true,
        waited_ms: Math.max(0, Math.trunc(Number(msg.waited_ms)) || 0),
        turns_at_send: Math.max(0, Math.trunc(Number(msg.turns_at_send)) || 0),
        before: look(msg.before), after: look(msg.after),
      } });
    }
    return undefined;
  }
  if (msg?.type === 'wg:chat-reply') {
    const link = linkWaitingFor(msg, sender);
    if (link) {
      link.pendingChat = null;
      const error = typeof msg.error === 'string' ? msg.error.slice(0, 1000) : '';
      // A new chat's own address, which it got once its first message was in.
      if (!error && link.chat?.web && link.chat.tabId === sender.tab.id) link.chat = { ...link.chat, path: msg.chat_path };
      send(link, { type: 'event', event: 'chat_reply', data: {
        tab: tabSummary(sender.tab), chat_path: msg.chat_path, delivery_id: msg.delivery_id, finished_at: Date.now(),
        // paused: the page could not find the message again, and nothing is to be sent again without the user.
        // timed_out: the answer did not finish while watched; it may still come, below the message.
        ...(error ? { error, ...(msg.paused === true ? { paused: true } : {}), ...(msg.timed_out === true ? { timed_out: true } : {}) }
          : { text: msg.text, code_blocks: msg.code_blocks, ...(Array.isArray(msg.visuals) ? { visuals: msg.visuals } : {}), markdown: typeof msg.markdown === 'string' ? msg.markdown : '' }),
      } });
    }
    return undefined;
  }
  if (msg?.type === MSG.wake) {
    connectAll({ now: true });
    return undefined;
  }
  if (msg?.type === MSG.tick && sender.tab) {
    // A hidden chat page waits on this clock: the worker's timers are not held back like the page's.
    setTimeout(() => sendResponse({}), Math.min(Math.max(Number(msg.ms) || 0, 0), 5_000));
    return true;
  }
  const handler = POPUP_HANDLERS[msg?.type];
  if (!handler) return undefined;
  handler(msg).then(
    (result) => sendResponse({ ok: true, ...result }),
    (err) => sendResponse({ ok: false, error: errorMessage(err) }),
  );
  return true; // keep the channel open for the async reply
});

chrome.commands.onCommand.addListener((command) => {
  if (command === 'pick-element') beginUserPick().catch((err) => flashBadgeError(errorMessage(err)));
});

let activeRequests = 0;
const checkForUpdate = createUpdateCheck({
  busy: () => Boolean(activeRequests || pick || [...links.values()].some(link => link.pendingChat || link.held.length)),
  async waitingForGemini() {
    // Ask the current script directly. Injecting new files here could replace a live reply watcher.
    const tabs = (await geminiTabs()).filter(tab => !tab.discarded);
    const results = await Promise.all(tabs.map(tab => withTimeout(chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => globalThis.__winGeminiNeon?.awaitingReply?.() || false,
    }), 5000, 'Gemini update check timed out')));
    return results.some(([injection]) => injection?.result);
  },
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === RECONNECT_ALARM) {
    connectAll();
    checkForUpdate();
  }
});

async function ensureReconnectAlarm() {
  if (!(await chrome.alarms.get(RECONNECT_ALARM))) {
    await chrome.alarms.create(RECONNECT_ALARM, { periodInMinutes: 0.5 });
  }
}

chrome.runtime.onInstalled.addListener(() => {
  ensureReconnectAlarm();
  injectNeonIntoOpenTabs();
  clearStaleMarks();
});
chrome.runtime.onStartup.addListener(() => {
  ensureReconnectAlarm();
  clearStaleMarks();
});

// Handy from the service worker console, and used by the end-to-end test.
globalThis.winGeminiBridge = { connect: connectAll, status: statusSnapshot, pick: beginUserPick };

ensureReconnectAlarm();
checkForUpdate();
refreshStatus();
connectAll();
