# chatcode bridge (Chrome extension)

Connects your Chrome to the local `chatcode` relay over a localhost WebSocket. With several terminals running, it connects to each of them (see [Several terminals](#several-terminals)).

- **Chat autopilot:** `chatcode` types its messages (bootstrap prompt, tool results, your follow-up tasks) into the chat itself, and the extension reports each finished reply back to it. No more copying and pasting between the terminal and Chrome. The chat is Gemini unless you pick ChatGPT, Claude or another chat site in `chatcode`'s web UI.
- **Element picking:** pick an element (toolbar popup or **Alt+Shift+P**) and press **[e]** in `chatcode` to put its details in Gemini's prompt box.
- **Browser tools:** Neon can call `browser_tabs`, `browser_query`, `browser_inspect` and `browser_pick` like any other relay tool.

## Install (unpacked)

1. Open `chrome://extensions` and leave **Developer mode** on for unpacked updates.
2. Click **Load unpacked** and choose this `chrome-extension/` folder.
3. Check that the ID is `jfhjphlnkfcilhmaibgmbecopnpndnij`. The `key` in `manifest.json` pins it, and `chatcode` only accepts connections from that origin.
4. Reload any Gemini tab that was already open, so it gets the extension's Gemini scripts.
5. Optional: to inspect `file://` pages, open the extension's **Details** and enable **Allow access to file URLs**.

**Updating:** After pulling, re-run `install.bat` to update the CLI. When upgrading from before 0.10.4, click Reload once in `chrome://extensions` in each profile. Future changes to the shared unpacked folder trigger an automatic reload when idle. Open Gemini tabs get the bridge scripts again. Refresh the page to pick up changes to the page-level script (`neon-page.js`). Chat sites other than Gemini need extension 0.7 or later, and 0.8 shows how their answers are coming along. 0.9 colors each terminal's chat tab and links open chats to a terminal; it asks for one new permission, **tab groups**, which Chrome may ask you to allow when you reload it. 0.9.1 adds **Show the chat window** and **Reload the chat page** to the web UI's **Fix or restart…** menu, and replaces chatcode's own unsent messages left in a chat's box. The popup shows the extension's version next to its name, and the version of `chatcode` it is connected to. From 0.9.2, `chatcode` says so in the terminal and in its chat view when Chrome is still running an older extension. 0.9.2 also gives each chat tab's badge its terminal's color. 0.9.3 lets a Chrome profile take a terminal over from another profile with **Connect here**.

## Choose the destination

`chatcode` types into Gemini by default once the extension is connected. To use ChatGPT, Claude, Grok, DeepSeek, Qwen or another chat site, pick it in the chat view of `chatcode`'s web UI; the extension follows the switch without reconnecting, and `chatcode` remembers it for its next run. Each site's chat opens in a minimized window of its own, as Gemini's does. Pick **Clipboard** there, or start `chatcode --no-autopilot`, to relay every message through the clipboard, with the extension serving only the browser tools. The [CLI guide](../README.md#choose-a-chat) covers page selectors for other sites and the image fallback.

## Use the built-in Gemini adapter

1. Make sure Chrome is signed in to Gemini and the mode picker shows the model you want (for example Neon).
2. Start `chatcode` in a terminal and type your first task. If the extension is still connecting, switch to your Gemini tab or click the extension icon. Press any key to use the clipboard instead.
3. `chatcode` opens a new Gemini chat in a minimized Chrome window of its own and sends the bootstrap prompt with your task. Messages are typed there in the background, so the tab you are on, such as the chatcode web UI, stays in front. To watch the chat, open that window from the taskbar. If you close it, the next message opens the chat again in a new one. An empty Gemini chat that already has a window to itself is reused.
4. From then on it runs by itself. Neon's tool calls run in the terminal, without asking except for calls with a safety warning, which wait for your approval in the terminal or in the web UI's chat. With `--mode tiered`, `[write]`, `[exec]` and `[desktop]` calls wait for it too. The results are typed back into the same chat. When Neon answers without a tool call, the terminal shows the answer.
5. Press **[t]** in the terminal for a follow-up task, or just type in the Gemini chat yourself: when Neon answers with a tool call, it's picked up either way.

| Key | What it does |
| --- | --- |
| **[t]** | Send a follow-up task to the relay chat. |
| **[b]** | Start over: send the bootstrap prompt to a new chat. |
| **[e]** | Put the last picked element in Gemini's prompt box (not sent), so you can add your question and press Enter. |
| **[g]** | Turn the Gemini autopilot off or on. When off, everything goes through the clipboard as before. |
| **[s]** | Tools, stats, and the autopilot's state, including the Gemini tabs it can see. |
| **[r]** | Copy the last outbound message to the clipboard, for pasting it yourself. |
| **[i]** | Copy a prepared image or screenshot. When a batch has several, choose the image by number. |

If the extension isn't connected, or a message can't be typed into Gemini, that message goes to the clipboard instead and the terminal says why: for example, the prompt box already holds unsent text, or a Gemini dialog, which the error names, covers the chat. Nothing you typed yourself in Gemini's prompt box is ever overwritten. An unsent chatcode message left there from an earlier run, such as a startup prompt, is replaced, and the terminal says so (0.9.1). A relay chat whose window was closed, or whose tab now shows another chat, is opened again in a new minimized window.

### Element picker

1. Click **Pick an element** in the popup (or press **Alt+Shift+P**), hover, then click. **↑ / ↓** move to the parent or child, **Enter** confirms and **Esc** cancels.
2. The terminal shows the element (with several terminals, each one does). Press **[e]** in the terminal you want: Chrome switches to its Gemini chat with the element in the prompt box. Add your question and send.
3. To let Neon ask instead, have it call `browser_pick`. The picker opens in the active tab and follows you when you switch tabs. Clicking an element sends the details straight back as the tool result.

### Reading quiz packs and source material

| What Neon needs | Tool to use |
| --- | --- |
| Files inside a ZIP | `zip_list` lists member names and sizes. Use `glob` and `offset` to narrow or page the list. |
| Text or JSON | `fs_read` reads a file or a named ZIP `member`. For minified JSON, use `offset` and `limit` to read character ranges. `fs_search` can search a specific large quiz file. |
| Exam or slide text | `document_read` returns the selected PDF page or PowerPoint slide and the total page or slide count. Page numbers start at 1. |
| A photo, diagram, or scanned worksheet | `image_view` prepares a JPEG preview up to 2048 pixels on its longest edge. Give it an image path, a PDF path and page, or an archive path and image member. PowerPoint pictures are typically under `ppt/media/`. |

The selected approval mode applies to image tools. Gemini and ChatGPT can receive previews in the same message as the tool result. ChatGPT requires bridge 0.10 or later. Automatic image batches can contain up to 5 MiB of previews. Individual ZIP members can be read up to 32 MiB uncompressed.

If automatic delivery fails, check the last chat turn and the current draft. Paste any missing result text, press **[i]** in the terminal for each missing image, and paste it into that same draft before sending. **[r]** copies the result text again.

While the picker is open, clicks on the page are swallowed, so picking a button doesn't press it. If you click to focus the Chrome window after coming back from the terminal, that click doesn't count as a pick.

## Neon tools

| Tool | What it returns |
| --- | --- |
| `browser_tabs` | Open tabs with ids, titles and URLs. The default target (the active tab of the focused window) is marked `*`. |
| `browser_query` | Matches for a CSS selector: a unique selector, text, key attributes, role/name, box and visibility for each. |
| `browser_inspect` | One element in depth: every attribute, computed styles, ancestors, children, XPath and sanitized outer HTML. |
| `browser_pick` | Whatever element the user clicks, with the same detail as `browser_inspect`. |

The default target is usually the Gemini chat itself, so Neon should call `browser_tabs` first and pass a `tab_id`. These are `[read]` tools, so they run without asking in every approval mode but `ask-all`, just like `fs_read`.

## Settings

| Where | Setting |
| --- | --- |
| `chatcode --bridge-port N` (or `WIN_GEMINI_BRIDGE_PORT`) | A fixed port to listen on. Without it, each terminal takes the first free port from `17337` to `17346`. The popup's **Connection** sets the first of the 10 ports the extension tries; change it only for a port outside that range. |
| `chatcode --no-autopilot` | Keep the extension for picking and browser tools only; relay messages through the clipboard. |
| `chatcode --max-auto-turns N` | Pause the autopilot after N tool-result turns in a row without you (default 30). **[g]** resumes it. |
| `chatcode --no-bridge` | Don't listen at all. The `browser_*` tools then report that the bridge is off. |
| `chatcode --bridge-allow-origin chrome-extension://<id>` | Trust another extension ID, for example if you change the manifest `key`. |

## Security and privacy

- `chatcode` binds `127.0.0.1` only, with an exclusive port bind on Windows.
- Handshakes without the pinned `chrome-extension://…` origin get HTTP 403. Web pages can't forge that header, and DNS-rebinding pages present their own origin. Rejected origins are reported once in the terminal.
- Each terminal serves one Chrome profile at a time. From 0.10.3, the extension requests JSON from `/probe` to display busy terminals before opening a socket. Older clients receive the protocol string. A second socket is still refused with close code 4002. To use two profiles, give each its own first port in the popup and start each terminal with a matching `--bridge-port`.
- **What the Gemini script reports:** only finished replies that belong to the relay: replies to a message `chatcode` sent, replies to a prompt starting with one of the relay's own headers, and replies containing relay tool-call JSON. Your other Gemini conversations are never sent to `chatcode`. Chats that load from history are never replayed, and `chatcode` ignores replies that finished before it started.
- The same tool-call JSON arriving from both the Gemini tab and the clipboard (if you also click Copy) runs only once.
- To keep a runaway loop in check, the autopilot pauses after `--max-auto-turns` turns in a row, and malformed JSON gets at most 3 automatic correction requests.
- On other sites, nothing is injected until it's needed. The inspector runs in Chrome's isolated world, in the top frame only.
- Before anything leaves the page, the following are redacted:
  - values of password fields, hidden inputs and fields that look secret (by name, id or autocomplete);
  - attributes named like tokens, CSRF, secrets, nonces or API keys;
  - the bodies of `<script>` and `<style>`;
  - SVG internals (dropped to save space).
- `<all_urls>` host access is what lets `chatcode` query a tab you didn't just click. Picks and queries still only happen when you or Neon ask for one.

## Several terminals

Each `chatcode` terminal listens on the first free port from 17337 to 17346, and the extension keeps a connection to every terminal it finds there. It finds a newly started terminal within about 30 seconds, or right away when you open the popup or switch back to a Gemini tab. The popup lists the terminals by folder, with the chat each one last typed into. Hover over one to see its session tag.

- A message from a terminal goes to that terminal's chat tab. A terminal with no chat yet never gets a tab that another terminal is using.
- Every finished relay reply goes to every terminal. Each terminal keeps only replies tagged with its session, or untagged replies from its own chat tab. The [CLI guide](../README.md#several-terminals) explains session tags.
- Replies from ChatGPT, Claude and other chat sites go only to the terminal whose message they answer.
- `browser_pick` answers the terminal that asked. A pick from the popup or **Alt+Shift+P** goes to every terminal; press **[e]** in the one you want.
- ChatCode remembers the first connected profile for each workspace. Other profiles wait three seconds before trying a free terminal. **Connect here** makes the selected profile the new preference. The popup flags a custom range and offers **Reset to 17337**. Keep **First port** set to `17337` (under **Connection** in the popup) in every profile so they all scan `17337`–`17346`. Other profiles then list the terminal with a dashed outline in its color and a **Connect here** button (0.9.3). That button takes the terminal over: the profile that had it shows the same button, and its chat tab loses the color. Then link a chat in the new profile under **This chat**. A profile never takes a terminal over by itself, and it connects again on its own only once no other profile has the terminal.

### Colors and linked chats (0.9)

- Each terminal's chat tab joins a tab group in that terminal's color, named `>_<first 4 letters of folder>`, and gets a thin stripe of the same color at the top of the page. The stripe sits in a closed shadow root, so it doesn't change the chat page. The popup lists the terminals with the same colors. A tab group you made yourself is left alone, and the stripe still shows the color.
- When a terminal's chat moves to another tab, or the terminal exits, the old tab leaves the group and loses its stripe. Colors left over from an earlier run are cleared when Chrome starts or the extension is reloaded.
- The extension's badge tells you what the tab you're looking at is to chatcode (0.9.2):

  | Badge | Meaning |
  | --- | --- |
  | **ON** in a terminal's color | This tab is that terminal's chat. |
  | **LINK** in grey | A chat site that no terminal uses. Click the icon to link it to a terminal. |
  | **ON** in dark slate, or the number of terminals | Any other tab, while the extension is connected. |
  | **PICK** in amber, **!** in red | Picking an element; an error, for a few seconds. |

- **This chat**, in the popup, shows whether the chat tab you're looking at belongs to a terminal. It has a button for each terminal: **Link to** or **Move it to**, followed by the terminal's folder. That terminal's web UI also lists every open chat under **Link a chat…**. The [CLI guide](../README.md#colors-and-linked-chats) covers both.
- A tab is linked to one terminal at a time. Linking it to another terminal tells the first one, which says so in red.
- A chat tab that could not take a message, for example because its box holds text you typed, still becomes the terminal's chat and takes its color (0.9.1). Sending again uses that window rather than opening another.
- Each Gemini reply names the terminal whose chat tab it came from (`owner_session`), so no other terminal runs its calls.

## Limitations

- The autopilot drives Gemini's web page the way you would, so a redesign of gemini.google.com can break it until the selectors in `src/neon.js` are updated. When that happens, messages fall back to the clipboard, and **[s]** lists the Gemini tabs with what the extension could find in each.
- Chrome holds back hidden tabs (a minimized window, or one fully covered by the terminal). It pauses animation frames there, and after 5 minutes hidden it runs a page's timers only about once a minute and stops giving it idle time. Gemini relies on all three to send a message and finish its answer. While the relay chat is hidden and a message is being typed or answered, `src/neon.js` therefore waits on the service worker's clock, and `src/neon-page.js` runs the waiting frame and idle callbacks and the timers that are due on each tick, so the autopilot works there at normal speed. `src/neon-page.js` is loaded when a Gemini tab opens, so reload Gemini tabs that were open before the extension was installed or updated. Memory Saver doesn't unload a relay chat, and one that was unloaded earlier is reloaded before the next message.
- ChatGPT, Claude, Grok, DeepSeek, Qwen and other chat sites are typed into by `src/web-chat.js`, with whatever page selectors `chatcode` sends (`src/win_gemini_cli/chat_targets.py`). Where none are given, it works the page out: the one text box, the send button beside it or else Enter, your message by its opening words, and the answer as the new markdown or conversation turn after it. A site redesign can break either way. For those sites, `src/neon-page.js` is registered when a terminal first sends a message there and also injected into the chat already open, so hidden chats keep going. Signed-out ChatGPT may take a message back and ask you to sign in: the terminal says so, and the message goes to the clipboard. A page that shows your message twice while it sets up a new chat, as ChatGPT can in a minimized window, still counts as the same conversation (0.9.2). If the tab stops showing the conversation before the answer comes, the error says what the tab shows instead.
- A desktop screenshot stays local by default. The chat can request a preview with `win_screenshot` and `attach: true`, or with `image_view`. Browser test results include their screenshot previews.
- Chrome blocks extensions on `chrome://` pages, the Chrome Web Store and other extensions' pages. The tools say so in their error.
- Only the top frame is inspected. Iframe contents and closed shadow roots are out of reach. Picks inside open shadow roots are supported, with a selector relative to the shadow root plus the host chain.
- A selector is unique when it's generated; dynamic pages can invalidate it later.

## Wire protocol (`win-gemini-bridge/v1`)

Before each connection attempt, the extension sends a plain `GET /probe`, which `chatcode` answers with the protocol name. It opens the WebSocket only if that succeeds, because Chrome lists every refused WebSocket on the extension's Errors page while a refused `fetch` stays silent. The probe also lets the popup tell "not running" apart from "wrong extension ID" and "port taken by another program". Chrome sends no `Origin` header on an extension's `fetch`, so the probe identifies the extension with an `X-Win-Gemini-Extension` header instead. That header is honoured only on `/probe`; the WebSocket handshake still requires the real `Origin`.

The protocol uses one JSON object per text frame. `src/win_gemini_cli/bridge.py` has the full description; in short:

- **CLI → extension:** `welcome` (with the terminal's `folder`, `session` tag and `chat_provider`), then `request {id, method, params}` with methods `tabs.list`, `dom.query`, `dom.inspect`, `dom.pick`, (feature `neon`) `neon.send` and `neon.status`, (feature `web_chat`) `chat.send`, and (feature `chat_progress`) `chat.finish {delivery_id}`, which has the chat page send the answer it shows now, finished or not, and (feature `chat_link`) `chat.tabs {origins}`, which lists the chat tabs open in Chrome with the terminal using each one and the last session tag its page shows, and `chat.link {tab_id, chat_path?, origins}`, which makes a tab this terminal's chat, and (feature `chat_window`) `chat.show {tab_id?, url?, origins}`, which brings the chat's window to the front and restores it if minimized, or opens `url` in a new focused window when the tab is gone, and `chat.reload {tab_id}`, which loads the chat page again. `info {folder, session, color, chat_provider}` reports a folder change or a chat picked in the web UI. An older extension ignores these fields and `info`. A terminal that already works with another Chrome profile sends `busy {folder, session, color}` and closes with code 4002, unless the extension connects to `/?takeover=1` (**Connect here**): then the profile that had it is closed with code 4004.
- **Extension → CLI:** `hello` (with `features`, `first_port` from 0.10.3, and from 0.9.3 `browser_id`, a random id for the Chrome profile, kept from run to run), then `response {id, ok, result|error}` (an error from `neon.send` or `chat.send` also carries the `tab` and `chat_path` the message was meant for, and a result carries `cleared_draft` when an unsent chatcode message was replaced), `event element_picked {tab, element}`, `event neon_reply {tab, chat_path, text, code_blocks, …}`, `event chat_reply {tab, chat_path, delivery_id, text, code_blocks}` (or `{…, error}` when the site dropped the message or its tab closed), (feature `chat_progress`) `event chat_progress {tab, chat_path, delivery_id, chars, busy, guessed}` at least every 2 s while an answer is awaited, with the answer so far as `text` and `code_blocks` whenever it changed, (feature `chat_link`) `event chat_linked {tab, chat_path}` when you link a chat to the terminal in the popup and `event chat_unlinked {tab, by}` when its chat is linked to another terminal, and a `ping` every 20 s, which keeps the MV3 service worker alive. `neon_reply` carries `owner_session`, the session tag of the terminal whose chat the tab is.

New abilities are announced in `hello.features` rather than by bumping the protocol: an older extension answers unknown methods with an error (so `chatcode` falls back to the clipboard), and an older `chatcode` ignores events it doesn't know.

The `neon_images` feature lets `neon.send` carry JPEG previews separately from its text. On success the tab returns the number of images in the submission. With `chat_targets` (0.7), the extension follows the `chat_provider` of `info` messages; `chatcode` asks you to reload an extension without it before typing into another chat site. With `chat_progress` (0.8), the chat view shows what the chat page sees while it waits, and offers **Use the answer so far**. With `chat_link` (0.9), each terminal's chat tab has its color, and open chats can be linked to a terminal; `chatcode` claims its chat again with `chat.link` when a reloaded extension connects. With `chat_window` (0.9.1), the web UI can show, reopen or reload the chat window.

The tests in `tests/test_browser_tools.py` check that the shared constants in `src/shared.js` (and those repeated in `src/neon.js`) match the Python side and that the manifest key still derives the trusted ID.

## Files

| File | Purpose |
| --- | --- |
| `manifest.json` | MV3 manifest, including the pinned `key`, the Gemini content scripts and the Alt+Shift+P command. |
| `src/background.js` | Service worker: the WebSocket client with reconnect alarm, request dispatch, pick sessions, the chat relay (which tab, new chats, forwarding replies) and the colors of linked chat tabs. |
| `src/neon.js` | Content script on gemini.google.com: types messages into the chat and reports finished relay replies. |
| `src/web-chat.js` | Injected into ChatGPT, Claude or another picked chat site: types a message, reports what it sees while the answer comes, then the answer, or why none came. |
| `src/neon-page.js` | Runs in the chat page's own world (Gemini, and any other site picked): keeps animation-frame and idle callbacks and due timers running while the tab is hidden. |
| `src/inspector.js` | Injected on demand: queries, element descriptions, redaction and the picker overlay. |
| `src/popup.*` | Toolbar popup: status, connected terminals in their colors, linking the chat you look at, Pick button, last picked element and first-port setting. |
| `src/shared.js` | Constants shared by the service worker and the popup. |
