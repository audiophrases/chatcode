// Constants shared by the service worker and the popup.
// BRIDGE_PROTOCOL, DEFAULT_PORT and PORT_COUNT must match src/win_gemini_cli/bridge.py (checked by the Python tests).

export const BRIDGE_PROTOCOL = 'win-gemini-bridge/v1';
export const DEFAULT_PORT = 17337;
// Each chatcode terminal takes the first free port of PORT_COUNT ports from the first port, and the
// extension connects to every terminal it finds there.
export const PORT_COUNT = 10;
// Plain-HTTP health check answered with BRIDGE_PROTOCOL; probing first keeps refused WebSocket
// attempts (which Chrome lists as extension errors) out of chrome://extensions.
export const PROBE_PATH = '/probe';
// Chrome sends no Origin header on an extension's fetch(), so the probe names the extension here.
export const EXTENSION_HEADER = 'X-Win-Gemini-Extension';

// WebSocket close codes the CLI uses for refusals that retrying immediately will not fix.
export const CLOSE_BUSY = 4002;
export const CLOSE_PROTOCOL_MISMATCH = 4003;
// Another Chrome profile took the terminal over with "Connect here" in its popup.
export const CLOSE_TAKEN = 4004;

// Messages between the popup / content script and the service worker.
export const MSG = {
  status: 'wg:status',            // SW -> popup broadcast
  getStatus: 'wg:get-status',     // popup -> SW
  startPick: 'wg:start-pick',     // popup -> SW
  sendPicked: 'wg:send-picked',   // popup -> SW: resend the last pick to chatcode
  reconnect: 'wg:reconnect',      // popup -> SW
  setPort: 'wg:set-port',         // popup -> SW
  picked: 'wg:picked',            // content script -> SW
  pickCancelled: 'wg:pick-cancelled', // content script -> SW
  neonReply: 'wg:neon-reply',     // Gemini content script (src/neon.js) -> SW: a finished relay reply
  wake: 'wg:wake',                // Gemini content script -> SW: the user is back on Gemini, reconnect now
  tick: 'wg:tick',                // chat page script -> SW: answer after `ms`, a clock for hidden tabs
  activeChat: 'wg:active-chat',   // popup -> SW: the chat site tab the popup was opened on
  linkTab: 'wg:link-tab',         // popup -> SW: make that tab the chat of the terminal on `port`
  takeOver: 'wg:take-over',       // popup -> SW: connect the terminal on `port`, used by another Chrome profile, here
};

// The chat sites chatcode knows (CHOICES in src/win_gemini_cli/chat_targets.py, checked by the Python tests). A tab on
// one of them can be linked to a terminal from the popup.
export const CHAT_SITES = {
  gemini: 'https://gemini.google.com',
  chatgpt: 'https://chatgpt.com',
  claude: 'https://claude.ai',
  grok: 'https://grok.com',
  deepseek: 'https://chat.deepseek.com',
  qwen: 'https://chat.qwen.ai',
};

// Each terminal's color (COLORS in src/win_gemini_cli/sessions.py), by the name Chrome gives that tab group color.
export const COLORS = {
  green: '#16a34a',
  blue: '#2563eb',
  purple: '#9333ea',
  orange: '#ea580c',
  cyan: '#0891b2',
  pink: '#db2777',
  yellow: '#ca8a04',
};

// What this extension can do beyond the browser_* tools, announced to chatcode in its hello message.
// chat_targets: the extension follows the chat a terminal picks in its web UI (info messages carry chat_provider).
// chat_link: chat tabs in their terminal's color, chat.tabs and chat.link.
// self_update: src/updates.js runs, so the extension reloads itself when its folder changes. Chrome keeps running the
// code it last loaded, even across restarts: without this, chatcode knows that code is older than the folder.
export const FEATURES = ['neon', 'neon_images', 'chatgpt_images', 'text_attachments', 'web_chat', 'chat_targets', 'chat_progress', 'chat_link', 'chat_window', 'chat_retrieve', 'self_update'];

export function errorMessage(err) {
  return (err && err.message) || String(err);
}
