import { COLORS, DEFAULT_PORT, MSG, errorMessage } from './shared.js';

const $ = (id) => document.getElementById(id);
const TITLES = { connected: 'Connected to chatcode', connecting: 'Connecting…', disconnected: 'Not connected' };

let status = null;
let lastPicked = null;
let here = null; // the chat site tab the popup was opened on, if any

async function ask(type, extra = {}) {
  const reply = await chrome.runtime.sendMessage({ type, ...extra });
  if (!reply?.ok) throw new Error(reply?.error || 'The extension did not answer.');
  return reply;
}

function showError(err) {
  const box = $('error');
  box.textContent = err ? errorMessage(err) : '';
  box.hidden = !err;
}

function connectedCount() {
  return (status?.terminals || []).filter((terminal) => terminal.state === 'connected').length;
}

function folderName(folder) {
  return folder.split(/[\\/]/).filter(Boolean).at(-1) || folder;
}

function terminalItem(terminal) {
  const item = document.createElement('li');
  item.dataset.state = terminal.problem ? 'problem' : terminal.busy ? 'busy' : terminal.state;
  if ((terminal.state === 'connected' || terminal.busy) && COLORS[terminal.color]) {
    item.style.setProperty('--terminal', COLORS[terminal.color]);
  }
  const dot = document.createElement('span');
  dot.className = 'dot';
  dot.setAttribute('aria-hidden', 'true');
  const body = document.createElement('div');
  body.className = 'terminal';
  const name = document.createElement('p');
  name.className = 'terminal-name';
  if (terminal.folder) {
    const port = document.createElement('span');
    port.className = 'terminal-port';
    port.textContent = `port ${terminal.port}`;
    name.append(folderName(terminal.folder), ' ', port);
  } else {
    name.textContent = `Port ${terminal.port}`;
  }
  const meta = document.createElement('p');
  meta.className = 'terminal-meta';
  if (terminal.state === 'connected') {
    meta.textContent = [terminal.folder, terminal.chat && `Chat: ${terminal.chat}`].filter(Boolean).join(' · ') || terminal.detail;
    if (terminal.session) item.title = `Session tag: ${terminal.session}`;
  } else {
    meta.textContent = terminal.detail;
  }
  body.append(name, meta);
  if (terminal.busy) {
    // Chrome in another profile has this terminal: take it over, to type into the chats of this profile.
    const take = document.createElement('button');
    take.type = 'button';
    take.className = 'take-over';
    take.textContent = 'Connect here';
    take.title = 'Connect this terminal to this Chrome profile instead. Its chats here can then be linked to it.';
    take.addEventListener('click', () => takeOver(terminal.port, take));
    body.append(take);
  }
  item.append(dot, body);
  return item;
}

async function takeOver(port, button) {
  showError(null);
  button.disabled = true;
  try {
    await ask(MSG.takeOver, { port });
  } catch (err) {
    showError(err);
    button.disabled = false;
  }
}

function renderStatus(next) {
  if (status?.port !== next.port) $('port').value = next.port;
  status = next;
  $('range-warning').hidden = next.port === DEFAULT_PORT;
  $('range-detail').textContent = next.defaultFound
    ? `ChatCode detected on port ${DEFAULT_PORT}, outside your scan range of ${next.port}–${next.last_port}.`
    : `Custom range ${next.port}–${next.last_port}. ChatCode starts at port ${DEFAULT_PORT} by default.`;
  $('reset-port').textContent = `Reset to ${DEFAULT_PORT}`;
  const count = connectedCount();
  $('status').dataset.state = next.state;
  $('status-title').textContent = next.picking
    ? 'Picking an element…'
    : count > 1 ? `Connected to ${count} terminals` : TITLES[next.state] || next.state;
  $('status-detail').textContent = next.detail;
  $('version').textContent = `v${next.version}`;
  const terminals = next.terminals || [];
  $('terminals').replaceChildren(...terminals.map(terminalItem));
  $('terminals').hidden = !terminals.length;
  if (next.last_port) $('port-last').textContent = `to ${next.last_port}`;
  renderPicked();
  renderHere();
}

// The chat this popup was opened on: which terminal it works for, in that terminal's color, and buttons that link
// it to another one.
function renderHere() {
  const section = $('here');
  const connected = (status?.terminals || []).filter((terminal) => terminal.state === 'connected');
  section.hidden = !here || !connected.length;
  if (section.hidden) return;
  const owner = connected.find((terminal) => terminal.port === here.owner_port);
  section.dataset.linked = String(Boolean(owner));
  section.style.setProperty('--terminal', COLORS[owner?.color] || 'currentColor');
  $('here-title').textContent = here.title || here.url;
  $('here-title').title = here.url;
  const state = $('here-state');
  if (owner) {
    const name = document.createElement('strong');
    name.textContent = `\u25cf ${folderName(owner.folder)}`;
    state.replaceChildren('Linked to ', name, '. Its tab has the same color.');
  } else {
    state.textContent = 'Not linked to a terminal. Link it to carry on this conversation there:';
  }
  $('here-links').replaceChildren(...connected.filter((terminal) => terminal !== owner).map((terminal) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.style.setProperty('--terminal', COLORS[terminal.color] || 'currentColor');
    button.textContent = `${owner ? 'Move it to' : 'Link to'} ${folderName(terminal.folder || `port ${terminal.port}`)}`;
    button.title = `Session ${terminal.session}: its next message goes to this chat`;
    button.addEventListener('click', () => linkHere(terminal.port, button));
    return button;
  }));
}

async function loadHere() {
  try {
    ({ chat: here = null } = await ask(MSG.activeChat));
  } catch {
    here = null;
  }
  renderHere();
}

async function linkHere(port, button) {
  showError(null);
  button.disabled = true;
  try {
    await ask(MSG.linkTab, { port });
    await loadHere();
  } catch (err) {
    showError(err);
    button.disabled = false;
  }
}

function renderPicked() {
  const section = $('picked');
  if (!lastPicked?.element) {
    section.hidden = true;
    return;
  }
  const { element, tab, sent } = lastPicked;
  section.hidden = false;
  $('picked-tag').textContent = `<${element.tag}>`;
  $('picked-page').textContent = tab?.title || tab?.url || '';
  $('picked-page').title = tab?.url || '';
  $('picked-selector').textContent = element.selector || '(no selector)';
  $('picked-text').textContent = element.text || '';
  $('picked-text').hidden = !element.text;
  const connected = status?.state === 'connected';
  $('send-picked').disabled = !connected;
  $('send-picked').textContent = sent ? 'Send again' : connectedCount() > 1 ? 'Send to the terminals' : 'Send to chatcode';
  $('picked-sent').textContent = sent ? 'Sent ✓' : connected ? '' : 'Not sent: chatcode is offline';
}

async function loadLastPicked() {
  ({ lastPicked = null } = await chrome.storage.session.get('lastPicked'));
  renderPicked();
}

async function init() {
  try {
    const reply = await ask(MSG.getStatus);
    renderStatus(reply.status);
    $('port').value = reply.status.port;
    if (reply.shortcut) {
      $('shortcut').textContent = reply.shortcut;
      $('shortcut').hidden = false;
    }
  } catch (err) {
    showError(err);
  }
  await loadLastPicked();
  await loadHere();
}

chrome.runtime.onMessage.addListener((msg) => {
  if (msg?.type === MSG.status) renderStatus(msg.status);
});

chrome.storage.session.onChanged.addListener((changes) => {
  if ('lastPicked' in changes) {
    lastPicked = changes.lastPicked.newValue ?? null;
    renderPicked();
  }
});

$('pick').addEventListener('click', async () => {
  showError(null);
  try {
    await ask(MSG.startPick);
    window.close(); // get out of the way so the page can be hovered
  } catch (err) {
    showError(err);
  }
});

$('copy-selector').addEventListener('click', async () => {
  const selector = lastPicked?.element?.selector;
  if (!selector) return;
  try {
    await navigator.clipboard.writeText(selector);
    $('picked-sent').textContent = 'Selector copied';
  } catch (err) {
    showError(err);
  }
});

$('send-picked').addEventListener('click', async () => {
  showError(null);
  try {
    await ask(MSG.sendPicked);
  } catch (err) {
    showError(err);
  }
});

$('reset-port').addEventListener('click', () => {
  $('port').value = DEFAULT_PORT;
  $('port-form').requestSubmit();
});

$('port-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  showError(null);
  try {
    await ask(MSG.setPort, { port: Number($('port').value) });
  } catch (err) {
    showError(err);
  }
});

$('reconnect').addEventListener('click', async () => {
  showError(null);
  try {
    await ask(MSG.reconnect);
  } catch (err) {
    showError(err);
  }
});

init();
