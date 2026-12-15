// Content script for gemini.google.com (isolated world). It lets chatcode type messages into the Gemini
// chat, and it reports each finished reply that belongs to a relay conversation, so the user no longer
// carries text between the terminal and Chrome by hand.
//
// Loaded by the manifest on Gemini pages, and injected again on demand by the service worker so tabs that
// were open before an extension reload work too. A classic script (not a module): constants are inlined
// and tests/test_browser_tools.py checks they match src/shared.js and the Python side.
(() => {
  // A tab keeps its isolated world (and this global) across extension reloads: keep a live copy of this
  // version, but replace one an older version left behind, or one whose extension was removed.
  const VERSION = globalThis.chrome?.runtime?.getManifest?.().version;
  const previous = globalThis.__winGeminiNeon;
  if (previous?.alive() && previous.version === VERSION) return;
  previous?.dispose();

  const MSG_REPLY = 'wg:neon-reply';
  const MSG_WAKE = 'wg:wake';
  const MSG_TICK = 'wg:tick';
  const FRAMES_EVENT = 'wg-run-frames'; // handled by src/neon-page.js
  // chatcode's own messages start with one of these, so a reply to them belongs to the relay. Both names count:
  // "win-gemini-relay" is from when chatcode worked only with Gemini (src/win_gemini_cli/protocol.py).
  const RELAY_PROMPT_RE = /(?:CHATCODE RELAY|WIN-GEMINI-RELAY) BOOTSTRAP|\|\s*(?:chatcode|win-gemini)-relay\/v1\]/;
  const RELAY_REPLY_RE = /"tool_calls"|(?:chatcode|win-gemini)-relay\/v1/;
  // A draft that starts like one of chatcode's messages was left unsent by an earlier run, and is replaced. A picked
  // element ([BROWSER ELEMENT]) waits in the box for the user's question, so it is not one. Same as src/web-chat.js.
  const LEFTOVER = /^\s*(?:#\s*)?(?:(?:CHATCODE RELAY|WIN-GEMINI-RELAY) BOOTSTRAP|\[(?:USER TASK|WINDOWS TOOL RESULT|RELAY PARSE ERROR|CHATCODE RECONNECT|SESSION CHANGE) \| (?:chatcode|win-gemini)-relay\/v1\])/;
  const STABLE_MS = 3000; // only used if Gemini's own "finished" markers are never seen on this page
  const SCAN_INTERVAL_MS = 1000;

  const handled = new WeakSet(); // model-response elements that were reported, or are history
  const tracked = new Map(); // model-response element -> { text, since, sawGenerating }
  const reportedTurns = new Set(); // turn ids already reported (Gemini may re-render a response)
  let expectReply = false; // set by send(): the next new response answers our message
  let sentPath = null; // location.pathname when send() submitted
  let promptsBeforeSend = new Set(); // the user-query elements on the page before send() posted its message
  let markersSeen = false; // Gemini's "finished" markers matched at least once here
  let scanQueued = false;

  const alive = () => Boolean(globalThis.chrome?.runtime?.id);

  // ------------------------------------------------------------------ page structure (checked Dec 2026)

  function visible(el) {
    return Boolean(el?.isConnected && el.getClientRects().length);
  }

  function iconsOf(button) {
    return [...button.querySelectorAll('[fonticon], [data-mat-icon-name]')].map(
      (icon) => icon.getAttribute('fonticon') || icon.getAttribute('data-mat-icon-name'),
    );
  }

  function findEditor() {
    const candidates = [
      ...document.querySelectorAll('rich-textarea .ql-editor[contenteditable="true"]'),
      ...document.querySelectorAll('[contenteditable="true"][role="textbox"]'),
    ];
    return candidates.find(visible) || null;
  }

  function editorText(editor) {
    return (editor?.innerText || '').trim();
  }

  function composer(editor) {
    return editor?.closest('input-area-v2') || editor?.closest('input-container, fieldset, form');
  }

  function inputButtons(editor) {
    const area = composer(editor) || document;
    return [...area.querySelectorAll('button')].filter(visible);
  }

  // Icon names first: unlike aria-labels they do not depend on the UI language.
  function isStopButton(button) {
    const icons = iconsOf(button);
    return (
      icons.includes('stop') ||
      icons.includes('stop_circle') ||
      button.classList.contains('stop') ||
      /^stop\b/i.test(button.getAttribute('aria-label') || '')
    );
  }

  function isSendButton(button) {
    if (isStopButton(button)) return false;
    const icons = iconsOf(button);
    return (
      icons.includes('arrow_upward') ||
      icons.includes('send') ||
      button.matches('[data-test-id="send-button"]') ||
      button.classList.contains('send-button') ||
      /^send\b/i.test(button.getAttribute('aria-label') || '')
    );
  }

  function isDisabled(button) {
    return button.disabled || button.getAttribute('aria-disabled') === 'true';
  }

  function responses() {
    return [...document.querySelectorAll('model-response')];
  }

  function markdownOf(response) {
    return (
      response.querySelector('message-content .markdown') ||
      response.querySelector('.markdown') ||
      response.querySelector('message-content')
    );
  }

  function generating(editor = findEditor()) {
    if (inputButtons(editor).some(isStopButton)) return true;
    const all = responses();
    const last = all[all.length - 1];
    return Boolean(last && markdownOf(last)?.getAttribute('aria-busy') === 'true');
  }

  // Gemini adds the action row (copy, redo, …) and marks the footer complete once a reply is done.
  function isFinished(response) {
    if (markdownOf(response)?.getAttribute('aria-busy') === 'true') return false;
    const done = Boolean(response.querySelector('.response-footer.complete, message-actions button'));
    if (done) markersSeen = true;
    return done;
  }

  function turnId(response) {
    return (
      response.closest('.conversation-container[id]')?.id ||
      response.querySelector('message-content[id]')?.id ||
      null
    );
  }

  function promptFor(response) {
    let query = response.closest('.conversation-container')?.querySelector('user-query');
    if (!query) {
      const earlier = [...document.querySelectorAll('user-query')].filter(
        (q) => q.compareDocumentPosition(response) & Node.DOCUMENT_POSITION_FOLLOWING,
      );
      query = earlier[earlier.length - 1];
    }
    if (!query) return '';
    const lines = [...query.querySelectorAll('.query-text-line')].map((line) => line.textContent);
    return lines.length ? lines.join('\n') : query.querySelector('.query-text')?.innerText || query.innerText || '';
  }

  function readResponse(response) {
    const markdown = markdownOf(response) || response;
    const codeBlocks = [...markdown.querySelectorAll('pre')].map((pre) => ({
      lang: (pre.closest('code-block')?.querySelector('.code-block-decoration > span')?.textContent || '').trim().toLowerCase(),
      code: pre.textContent,
    }));
    // The answer as Markdown too (src/markdown.js, loaded before this), for chatcode's chat view.
    const convert = globalThis.__chatcodeMarkdown;
    return { text: markdown.innerText.trim(), code_blocks: codeBlocks,
      markdown: typeof convert === 'function' ? convert(markdown) : '' };
  }

  // ------------------------------------------------------------------ watching for finished replies

  // A new chat gets its own path (/app -> /app/<id>) once the first message is sent.
  const isNewChat = (path) => /^(\/u\/\d+)?\/app\/?$/.test(path);

  function sameChat(before, now) {
    if (before === now) return true;
    return isNewChat(before) && now.startsWith(`${before.replace(/\/$/, '')}/`);
  }

  // Turns Gemini shows above the message send() posted are history, loaded late (a chat that was just opened
  // or reloaded) or on scrolling up, never its answer. Until the posted message shows, nothing is ruled out.
  function belowSentPrompt(response) {
    const posted = [...document.querySelectorAll('user-query')].filter((query) => !promptsBeforeSend.has(query));
    const last = posted[posted.length - 1];
    return !last || Boolean(last.compareDocumentPosition(response) & Node.DOCUMENT_POSITION_FOLLOWING);
  }

  function scan() {
    scanQueued = false;
    if (!alive()) {
      dispose();
      return;
    }
    // The user opened another chat while we waited: its history is not the reply we expect.
    if (expectReply && !sameChat(sentPath, location.pathname)) expectReply = false;
    const all = responses();
    const last = all[all.length - 1];
    const busy = generating();
    for (const response of all) {
      if (handled.has(response)) continue;
      let entry = tracked.get(response);
      if (!entry) {
        // Already finished when first seen: history (an older chat loading), not a reply being written now.
        if (isFinished(response) && !(expectReply && belowSentPrompt(response))) {
          handled.add(response);
          continue;
        }
        entry = { text: null, since: Date.now(), sawGenerating: false };
        tracked.set(response, entry);
      }
      if (busy && response === last) entry.sawGenerating = true;
      const text = markdownOf(response)?.textContent || '';
      if (expectReply && response === last && text && belowSentPrompt(response)) {
        markdownOf(response).scrollIntoView({ block: 'end', inline: 'nearest', behavior: 'instant' });
      }
      if (text !== entry.text) {
        entry.text = text;
        entry.since = Date.now();
      }
      const settled = isFinished(response) || (!markersSeen && text.trim() && Date.now() - entry.since >= STABLE_MS);
      if (!busy && settled) finish(response, entry);
    }
    for (const response of tracked.keys()) {
      if (!response.isConnected) tracked.delete(response);
    }
    if (document.hidden && (expectReply || tracked.size)) pump();
  }

  async function finish(response, entry) {
    handled.add(response);
    tracked.delete(response);
    const answeredSend = expectReply;
    // Only replies seen being written (or answering our own send) count; this keeps old chats from replaying.
    if (!answeredSend && !entry.sawGenerating) return;
    const turn = turnId(response);
    if (turn) {
      if (reportedTurns.has(turn)) return;
      reportedTurns.add(turn);
    }
    expectReply = false;
    const { text, code_blocks, markdown } = readResponse(response);
    const promptIsRelay = RELAY_PROMPT_RE.test(promptFor(response).slice(0, 600));
    const replyIsRelay = RELAY_REPLY_RE.test(text) || code_blocks.some((block) => RELAY_REPLY_RE.test(block.code));
    // An ordinary Gemini conversation is none of chatcode's business.
    if (!answeredSend && !promptIsRelay && !replyIsRelay) return;
    const path = location.pathname;
    const elements = globalThis.__chatcodeVisuals?.([response]) || [];
    const visuals = elements.length ? await globalThis.__chatcodeCapture(elements) : [];
    notify({
      type: MSG_REPLY,
      reply: {
        turn_id: turn,
        chat_path: path,
        text: text || (visuals.length ? 'Visual answer' : ''),
        code_blocks, markdown,
        ...(visuals.length ? { visuals } : {}),
        prompt_is_relay: promptIsRelay,
        answered_send: answeredSend,
      },
    });
  }

  function queueScan() {
    if (scanQueued) return;
    scanQueued = true;
    sleep(150).then(scan);
  }

  // The interval timer below barely runs in a page that has been hidden for a while (see sleep), so while a
  // reply is expected or being written there, scans also follow the service worker's clock.
  let pumping = false;
  async function pump() {
    if (pumping) return;
    pumping = true;
    try {
      while (alive() && document.hidden && (expectReply || tracked.size)) {
        await sleep(SCAN_INTERVAL_MS);
        scan();
      }
    } finally {
      pumping = false;
    }
  }

  function notify(message) {
    try {
      chrome.runtime.sendMessage(message).catch(() => {});
    } catch {
      dispose(); // the extension was reloaded or removed
    }
  }

  // ------------------------------------------------------------------ sending a message

  // Chrome lets a page that has been hidden for 5 minutes (a minimized window, or one the terminal covers)
  // wake from a chain of timers only once a minute, which stalls every wait below. A hidden page therefore
  // waits for an answer from the service worker instead: a message, not a timer. Each wake-up also lets
  // src/neon-page.js run the frame callbacks Gemini is waiting on. The timer stays as the fallback.
  function sleep(ms) {
    if (!document.hidden) return new Promise((resolve) => setTimeout(resolve, ms));
    return new Promise((resolve) => {
      const fallback = setTimeout(resolve, ms);
      const wake = () => {
        clearTimeout(fallback);
        document.dispatchEvent(new CustomEvent(FRAMES_EVENT));
        resolve();
      };
      try {
        chrome.runtime.sendMessage({ type: MSG_TICK, ms }).then(wake, () => {});
      } catch {
        // the extension was reloaded or removed: the timer still ends the wait
      }
    });
  }

  // Resolve with the first truthy value of check(); on timeout reject with failMessage, or resolve null.
  async function waitFor(check, timeoutMs, failMessage) {
    const deadline = Date.now() + Math.max(0, timeoutMs);
    for (;;) {
      const value = check();
      if (value) return value;
      if (Date.now() >= deadline) {
        if (failMessage) throw new Error(failMessage);
        return null;
      }
      await sleep(100);
    }
  }

  function placeCaretAtEnd(el) {
    const range = document.createRange();
    range.selectNodeContents(el);
    range.collapse(false);
    const selection = getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }

  // 'type' uses the editing command that typing uses: the text arrives exactly as written, one paragraph per
  // line, and 28,000 characters take about a second. 'paste' goes through Gemini's paste handling, which turns
  // Markdown such as "- item" or "1. item" into lists and drops the markers and the indentation (checked
  // Dec 2026), so it is only the fallback for a page that ignores the command. Returns whether the box changed.
  function insertText(editor, text, how = 'type') {
    const before = editor.innerText;
    editor.focus();
    placeCaretAtEnd(editor);
    if (how === 'type') {
      document.execCommand('insertText', false, text);
    } else {
      const data = new DataTransfer();
      data.setData('text/plain', text);
      editor.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }));
    }
    return editor.innerText !== before;
  }

  function typeOrPaste(editor, text) {
    if (!insertText(editor, text, 'type')) insertText(editor, text, 'paste');
  }

  // Take back text this script typed into a box that was empty before.
  function clearDraft(editor) {
    editor.focus();
    const range = document.createRange();
    range.selectNodeContents(editor);
    const selection = getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    document.execCommand('delete');
    return !editorText(editor);
  }

  function pressEnter(editor) {
    editor.focus();
    let keydownHandled = false;
    for (const type of ['keydown', 'keypress', 'keyup']) {
      if (type === 'keypress' && keydownHandled) continue;
      const unhandled = editor.dispatchEvent(
        new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }),
      );
      if (type === 'keydown') keydownHandled = !unhandled;
    }
  }

  // Gemini only updates in a hidden tab thanks to src/neon-page.js, which a tab loaded before the extension
  // was installed or reloaded does not have.
  function hiddenHint() {
    if (!document.hidden) return '';
    return document.documentElement.dataset.winGeminiFrames === undefined
      ? ' The Gemini tab is in the background; reload it once (it was opened before the extension was updated) or bring Chrome to the front.'
      : ' The Gemini tab is in the background; bringing Chrome to the front may help.';
  }

  function openDialog() {
    return [...document.querySelectorAll('dialog[open], [role="dialog"][aria-modal="true"], mat-dialog-container')]
      .find(visible) || null;
  }

  const hasModal = () => Boolean(openDialog());

  // Why the composer cannot take a new message now, or '' when it can.
  function composerProblem(editor) {
    if (!editor) return "Gemini's prompt box is gone. Make sure the tab is signed in and has finished loading.";
    const dialog = openDialog();
    if (dialog) {
      // Its heading, or else its first line that reads like one rather than a button or a language picker.
      const heading = dialog.querySelector('h1, h2, h3, [role="heading"], [mat-dialog-title], .mat-mdc-dialog-title');
      const lines = (heading?.innerText || dialog.innerText || '').split('\n').map((line) => line.trim()).filter(Boolean);
      const title = (lines.find((line) => line.split(/\s+/).length >= 3) || lines[0] || '').slice(0, 80);
      return `A Gemini dialog is open${title ? ` ("${title}")` : ''}. Close it in the Gemini window, then send again.`;
    }
    if (editorText(editor)) return "Gemini's prompt box already has unsent text. Send or clear it, then try again.";
    if (previews(editor).length) {
      return "Gemini's prompt box already has an attachment. Send or remove it, then try again.";
    }
    return '';
  }

  function previews(editor) {
    const selector = 'uploader-file-preview, file-preview, [data-test-id*="file-preview"], ' +
      '[data-test-id*="image-preview"], img[src^="blob:"], img[src^="data:image/jpeg"], img[src^="data:image/png"]';
    const nodes = [...(composer(editor)?.querySelectorAll(selector) || [])].filter(visible);
    return nodes.filter((node) => !nodes.some((other) => other !== node && other.contains(node)));
  }

  const isTextFile = ({ mime }) => (mime || '').startsWith('text/');

  function uploading(editor) {
    return [...(composer(editor)?.querySelectorAll('[aria-busy="true"], [role="progressbar"], mat-progress-spinner') || [])]
      .some(visible);
  }

  // Every attachment shows in the box, none still uploading, and each picture with its thumbnail (or name). A text
  // file shows as a chip, which may shorten a long name such as tool_output_call_1_win_powershell_…_7ea8238f.txt
  // (Dec 2026): a chip counts without its name, since the box held no attachment before chatcode pasted.
  function imagesReady(editor, images) {
    const items = previews(editor);
    if (items.length < images.length || uploading(editor)) return false;
    return images.filter((image) => !isTextFile(image)).every(({ name }) => items.some((node) => {
      const img = node.matches('img') ? node : node.querySelector('img');
      return Boolean(img?.complete && img.naturalWidth > 0) ||
        [node.textContent, node.title, node.getAttribute('aria-label')].some((value) => value?.includes(name));
    }));
  }

  // What the box shows of the attachments, for an error that says why they were not confirmed.
  function attachmentState(editor, images) {
    if (!editor) return "Gemini's prompt box is gone";
    const shown = previews(editor).map((node) => JSON.stringify(
      (node.innerText || node.getAttribute('aria-label') || node.tagName.toLowerCase()).replace(/\s+/g, ' ').trim().slice(0, 60)));
    return `it shows ${shown.length} of ${images.length}${uploading(editor) ? ', still uploading' : ''}` +
      (shown.length ? `: ${shown.join(', ')}` : '');
  }

  // Click each attachment's remove button. Returns whether the box shows none any more.
  async function removeAttachments(editor) {
    const label = /\b(remove|delete|cancel|close)\b/i;
    for (const node of previews(editor)) {
      const button = [...node.querySelectorAll('button, [role="button"]')].find((el) => label.test(
        [el.getAttribute('aria-label'), el.title, el.getAttribute('data-test-id'), el.getAttribute('mattooltip')]
          .filter(Boolean).join(' ')));
      button?.click();
    }
    return Boolean(await waitFor(() => !previews(findEditor() || editor).length, 3000, null));
  }

  // A message that cannot go with its attachments is taken back out of the box, the files chatcode pasted and the
  // text it typed (`typed`, when the box shows exactly that), so the box does not keep half a message nobody sends.
  // Stage "attachments" tells chatcode the box is empty again: it may send the message without the files.
  async function takeBack(why, text = '', typed = false) {
    const live = findEditor();
    let cleared = false;
    if (live && !hasModal()) {
      if (typed && editorText(live) && sameText(editorText(live), text, true)) clearDraft(live);
      cleared = await removeAttachments(live) && !editorText(findEditor() || live);
    }
    const error = new Error(`${why}. ${cleared ? 'chatcode took its message back out of the prompt box.'
      : 'Check the prompt box in the Gemini window, remove what chatcode left there, then send again.'}`);
    if (cleared) error.stage = 'attachments';
    return error;
  }

  function pasteImages(editor, images) {
    const data = new DataTransfer();
    for (const { name, data: encoded, mime } of images) {
      const bytes = Uint8Array.from(atob(encoded), (ch) => ch.charCodeAt(0));
      const type = mime || 'image/jpeg';
      data.items.add(new File([bytes], name, { type }));
    }
    editor.focus();
    editor.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }));
  }

  // Line breaks, indentation and invisible formatting characters do not count when comparing the draft:
  // Gemini keeps each line as a paragraph of its own. `lists` also ignores list markers at line starts,
  // for text that went through Gemini's paste handling, and for the posted prompt, which Gemini renders.
  const LIST_MARKER = /^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+/gmu;
  const normalize = (value, lists = false) => (lists ? value.replace(LIST_MARKER, '') : value)
    .normalize('NFC').replace(/\p{Cf}+/gu, '').replace(/\s+/gu, ' ').trim();
  const canonical = (value, lists = false) => normalize(value, lists).replace(/ /g, '');
  const sameText = (actual, text, lists = false) => canonical(actual, lists) === canonical(text, lists);

  // Why the prompt box does not hold the typed message, for the error the terminal shows. Characters outside
  // printable ASCII are spelled \uXXXX so look-alikes show up.
  function draftMismatch(typedInto, text, images, lists) {
    const live = findEditor();
    if (!live) return "Gemini's prompt box disappeared after typing";
    if (hasModal()) return 'a dialog opened over the chat';
    const notes = [];
    const actual = normalize(editorText(live), lists);
    const expected = normalize(text, lists);
    if (!sameText(actual, expected)) {
      // The first difference, skipping spaces as the comparison does.
      let a = 0;
      let e = 0;
      for (;;) {
        while (actual[a] === ' ') a += 1;
        while (expected[e] === ' ') e += 1;
        if (a >= actual.length || e >= expected.length || actual[a] !== expected[e]) break;
        a += 1;
        e += 1;
      }
      const near = (value, at) => JSON.stringify(value.slice(Math.max(0, at - 15), at + 25))
        .replace(/[^\x20-\x7e]/g, (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, '0')}`);
      notes.push(`the box text (${actual.length} characters, ${expected.length} expected) differs at ` +
        `character ${e}: ${near(actual, a)} instead of ${near(expected, e)}`);
    } else if (images.length && !imagesReady(live, images)) {
      notes.push(`the attachments are not ready: ${attachmentState(live, images)}`);
    }
    if (live !== typedInto) notes.push('Gemini replaced the prompt box after typing');
    const boxes = [...document.querySelectorAll('[contenteditable="true"], [contenteditable="plaintext-only"], textarea')]
      .filter(visible).length;
    if (boxes > 1) notes.push(`${boxes} editable boxes are visible on the page`);
    return notes.join('; ');
  }

  async function send({ text, images = [], submit = true, timeout_ms: timeoutMs = 120_000,
                        chat_path: expectedPath = location.pathname } = {}) {
    if (typeof text !== 'string' || !text.trim()) throw new Error('There is nothing to send.');
    const deadline = Date.now() + timeoutMs;
    const remaining = (max) => Math.min(max, deadline - Date.now());
    let editor = await waitFor(
      findEditor,
      Math.min(20_000, timeoutMs),
      "Gemini's prompt box did not appear. Make sure the tab is signed in and has finished loading.",
    );
    const checkChat = () => {
      if (!sameChat(expectedPath, location.pathname)) throw new Error('The Gemini tab changed chats during delivery.');
    };
    checkChat();
    const draft = editorText(editor);
    if (!submit) {
      // Put it in the box for the user to add a question; keep whatever they already typed.
      typeOrPaste(editor, `${draft ? '\n\n' : ''}${text}\n\n`);
      editor.focus();
      return { chat_path: location.pathname, submitted: false };
    }
    // chatcode's own message, left unsent by an earlier run, is replaced; anything else in the box is the user's.
    const leftover = draft && LEFTOVER.test(draft) ? draft : '';
    if (leftover && !clearDraft(editor)) {
      throw new Error("Gemini's prompt box holds an unsent chatcode message that could not be cleared. Clear it in the Gemini window, then send again.");
    }
    if (draft && !leftover) {
      const words = draft.trim().replace(/\s+/g, ' ');
      throw new Error(`Gemini's prompt box already holds text that chatcode did not type ("${words.length > 60 ? `${words.slice(0, 59)}…` : words}"). ` +
        'Send or clear it in the Gemini window, then send again.');
    }
    // A conversation that was just opened or reloaded shows its earlier turns a moment after the prompt box.
    if (!isNewChat(location.pathname)) await waitFor(() => document.querySelector('user-query'), remaining(10_000), null);
    await waitFor(
      () => !generating(),
      deadline - Date.now(),
      `Gemini is still writing its previous answer.${hiddenHint()}`,
    );

    // Gemini can replace the editor as it finishes its answer. Reacquire it before touching the draft.
    checkChat();
    editor = findEditor();
    const problem = composerProblem(editor);
    if (problem) throw new Error(problem);
    // A text file is uploaded and read by Gemini before it enables Send: it may take longer than a picture.
    const texts = images.some(isTextFile);
    if (images.length) {
      pasteImages(editor, images);
      const ready = await waitFor(() => imagesReady(findEditor(), images), remaining(texts ? 45_000 : 20_000), null);
      checkChat();
      if (!ready) {
        throw await takeBack(`Gemini did not confirm the attachments: ${attachmentState(findEditor(), images)}`);
      }
      editor = findEditor();
      if (!editor || editorText(editor) || hasModal()) throw await takeBack("Gemini's draft changed during the upload");
    }
    scan(); // settle anything that just finished, then treat the rest of the page as history
    for (const response of responses()) {
      if (!tracked.has(response)) handled.add(response);
    }
    const queriesBefore = new Set(document.querySelectorAll('user-query'));
    let pasted = false;
    const typed = insertText(editor, text, 'type');
    const ownsDraft = () => {
      checkChat();
      const live = findEditor();
      return live && !hasModal() && sameText(editorText(live), text, pasted) &&
        (!images.length || imagesReady(live, images)) && live;
    };
    if (!typed || !await waitFor(ownsDraft, remaining(2500), null)) {
      // The page ignored or changed the typed text. The box was empty, so take it back out and paste instead.
      const live = findEditor();
      if (live && !hasModal() && clearDraft(live)) {
        pasted = true;
        insertText(live, text, 'paste');
      }
      if (!pasted || !await waitFor(ownsDraft, remaining(4000), null)) {
        const detail = draftMismatch(editor, text, images, pasted);
        const why = `Gemini did not accept the complete draft${detail ? `: ${detail}` : ''}`;
        if (images.length) throw await takeBack(why, text, true);
        throw new Error(`${why}.`);
      }
    }

    const sendButton = () => inputButtons(findEditor()).find((b) => isSendButton(b) && !isDisabled(b));
    const button = await waitFor(sendButton, remaining(images.length ? (texts ? 45_000 : 15_000) : 5000), null);
    const live = ownsDraft();
    if (!live || Date.now() >= deadline || (!button && (images.length || inputButtons(live).some(isSendButton)))) {
      if (images.length) {
        throw await takeBack(`The draft changed or Gemini has not enabled Send (${attachmentState(findEditor(), images)})`,
          text, true);
      }
      throw new Error('The draft changed or Gemini has not enabled Send. Check the draft before sending.');
    }
    const submittedDraft = editorText(live);
    const newQueries = () => [...document.querySelectorAll('user-query')].filter((q) => !queriesBefore.has(q));
    const accepted = () => {
      checkChat();
      const queries = newQueries();
      const current = findEditor();
      return generating() || queries.some((q) => canonical(q.innerText, true).includes(canonical(text, true))) ||
        (queries.length && current && !editorText(current));
    };
    expectReply = true;
    sentPath = location.pathname;
    promptsBeforeSend = queriesBefore;
    if (document.hidden) pump();
    try {
      if (button) button.click();
      else pressEnter(live);
      if (button && !await waitFor(accepted, remaining(3000))) {
        // A click can be ignored while the input controls settle. Retry only the submission,
        // and only if the exact draft is still present in the same idle composer.
        const retryEditor = ownsDraft();
        if (retryEditor === live && editorText(live) === submittedDraft && !newQueries().length &&
            Date.now() < deadline && sendButton() && !accepted()) pressEnter(live);
      }
      await waitFor(
        accepted,
        remaining(15_000),
        `Could not confirm submission. Check the latest turn and draft before sending again.${hiddenHint()}`,
      );
    } catch (err) {
      expectReply = false;
      throw err;
    }
    return { chat_path: location.pathname, submitted: true, image_count: images.length,
      ...(leftover ? { cleared_draft: leftover.trim().slice(0, 200) } : {}) };
  }

  function status() {
    const editor = findEditor();
    return {
      ready: Boolean(editor),
      generating: editor ? generating(editor) : false,
      draft_chars: editor ? editorText(editor).length : 0,
      chat_path: location.pathname,
      responses: responses().length,
    };
  }

  async function run(command, args) {
    try {
      if (command === 'send') return { ok: true, result: await send(args) };
      if (command === 'status') return { ok: true, result: status() };
      return { ok: false, error: `Unknown Gemini page command '${command}'.` };
    } catch (err) {
      return { ok: false, error: err?.message || String(err), ...(err?.stage ? { stage: err.stage } : {}) };
    }
  }

  // ------------------------------------------------------------------ lifecycle

  // Coming back to the Gemini tab is a good moment for the worker to reconnect to chatcode right away.
  function wake() {
    if (document.visibilityState === 'visible') notify({ type: MSG_WAKE });
  }

  const observer = new MutationObserver(queueScan);
  const timer = setInterval(scan, SCAN_INTERVAL_MS);

  function dispose() {
    observer.disconnect();
    clearInterval(timer);
    document.removeEventListener('visibilitychange', wake);
    window.removeEventListener('focus', wake);
    if (globalThis.__winGeminiNeon === api) delete globalThis.__winGeminiNeon;
  }

  const api = { alive, dispose, run, version: VERSION, awaitingReply: () => expectReply };
  globalThis.__winGeminiNeon = api;
  observer.observe(document.documentElement, {
    subtree: true,
    childList: true,
    characterData: true,
    attributes: true,
    attributeFilter: ['aria-busy', 'class'],
  });
  document.addEventListener('visibilitychange', wake);
  window.addEventListener('focus', wake);
  scan();
  wake();
})();
