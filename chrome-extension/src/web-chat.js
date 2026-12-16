// Chrome serializes this function into the chosen tab's isolated world. Keep its helpers local.
//
// It types `text` into a chat site's message box, sends it, and reports the reply to this message only (not
// history, not other conversations) as wg:chat-reply. Or it reports why no reply is coming:
// - the message went from the page and, looked for again, is still not there with an answer below it (signed-out
//   ChatGPT takes a message back, with "Sign in to continue"). That report is marked `paused`: chatcode waits for
//   the user and does not send the message again;
// - the tab went to another conversation;
// - no answer could be found on the page within 3 minutes, or none finished within 10 (marked `timed_out`; the
//   watch goes on past 10 minutes while the page still works on the answer, for up to an hour).
// With retrieve=true it only reads a completed reply to the latest, exactly matching message.
// While it waits it reports what it sees (wg:chat-progress). chatcode's "Use the answer so far" sets
// __webAIChatFinish to the delivery's id (src/background.js), and the answer then on the page is reported as it is.
//
// Each site's selectors come from chatcode (src/win_gemini_cli/chat_targets.py), and any of them may be left out.
// Where one is left out, or finds nothing because the site has changed its page, it works out the page as a person
// would:
// - the message box is the one text box on the page;
// - the send button is the submit or "Send" button next to it, or else Enter sends;
// - your message is where the page shows its opening words;
// - the answer is the rendered markdown (or the conversation turn) that comes after your message.
// The chat usually sits in a minimized window: src/neon-page.js keeps the page going there, and waits here
// use the service worker's clock, as in src/neon.js.
export async function deliverToChat({ url, text, selectors, submit, retrieve = false, images = [], new_chat: newChat, delivery_id: deliveryId, site }) {
  site = site || location.host;
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const all = (selector, root = document) => [...root.querySelectorAll(selector)].filter(visible);
  // Why the page may not be taking the message: a dialog over it, or a sign-in page.
  const obstacle = () => {
    const dialog = all('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]')
      .find(el => el.innerText.trim());
    if (dialog) {
      const lines = dialog.innerText.split('\n').map(line => line.trim()).filter(Boolean);
      const title = (lines.find(line => line.split(/\s+/).length >= 3) || lines[0] || '').slice(0, 80);
      return ` ${site} shows a dialog ("${title}"): answer it in the ${site} tab, then send again.`;
    }
    if (/log-?in|sign-?in|auth/i.test(location.pathname)) {
      return ` ${site} shows a sign-in page: sign in in the ${site} tab, then start a new chat.`;
    }
    return '';
  };
  const fail = (message, stage) => {
    const error = new Error(message + obstacle());
    if (stage) error.stage = stage;
    throw error;
  };
  try {
    const start = location.href;
    if (start !== url) throw new Error(retrieve ? 'The chat changed address. Try again in the correct conversation.' :
      `The ${site} tab changed address before the message was typed.`);
    const chatgpt = location.origin === 'https://chatgpt.com';
    if (images.length && location.origin !== 'https://chatgpt.com') throw new Error('The image destination changed.');
    // Chrome holds back a hidden tab's timers: wake on the service worker's clock instead, and let the page catch
    // up on the frames and timers it was owed (src/neon-page.js).
    const sleep = ms => new Promise(resolve => {
      if (!document.hidden) return setTimeout(resolve, ms);
      const fallback = setTimeout(resolve, ms);
      try {
        chrome.runtime.sendMessage({ type: 'wg:tick', ms }).then(() => {
          clearTimeout(fallback);
          document.dispatchEvent(new CustomEvent('wg-run-frames'));
          resolve();
        }, () => {});
      } catch {
        // the extension was reloaded: the timer still ends the wait
      }
    });
    // A site's own selectors come first. Where one finds nothing (the site has changed its page since), the general
    // rules take over, as on a site chatcode does not know.
    const anyEditor = 'textarea, [contenteditable="true"], [contenteditable="plaintext-only"]';
    const anySend = 'button[type="submit"], button[aria-label^="send" i], button[data-testid="send-button"], [role="button"][aria-label^="send" i]';
    const editorSelector = selectors.composer || anyEditor;
    const replySelector = selectors.reply || '[data-message-author-role="assistant"], [data-message-role="assistant"], [data-role="assistant"], [data-testid="assistant-message"]';
    const busySelector = selectors.busy || 'button[aria-label^="stop" i], [data-testid^="stop" i], [aria-busy="true"]';
    const userSelector = selectors.user || '[data-message-author-role="user"], [data-message-role="user"], [data-role="user"], [data-testid="user-message"]';
    const sendSelector = selectors.send || anySend;
    // Where an answer usually is when the site does not mark it: rendered markdown, else a conversation turn
    // (else, below, whatever follows your message's turn).
    const guessedReplies = ['[class*="markdown" i], [class*="prose" i]', 'article, [role="article"]'];
    const normalize = s => s.replace(/\s+/gu, ' ').trim();
    const canonical = s => s.normalize('NFC').replace(/[\s\p{Cf}]+/gu, '');
    // Text as a page may show it: rendered markdown drops the #, *, _ and backticks.
    const loose = s => canonical(s).replace(/[#*_`>~|\\-]/g, '');
    const textOf = el => el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement ? el.value : el.innerText;
    const busy = () => all(busySelector).length > 0 || (chatgpt &&
      all('[data-composer-footer-responsive] button:is([aria-label="Stop" i], [aria-label^="Stop generating" i])').length > 0);
    const outermost = list => list.filter(el => !list.some(other => other !== el && other.contains(el)));
    const follows = (first, el) => first.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING && !first.contains(el) && !el.contains(first);
    // ChatGPT draws a conversation as keyed turns: its Codex transcript (/local/), which a new chat can switch to after
    // submitting, and its ordinary chats (/c/, signed in, Dec 2026). Each turn holds the user's bubble, intermediate
    // activity and a separately marked final answer. The page keeps only a few turns around the visible part of the
    // conversation (three, Dec 2026) and draws others as it scrolls, so a turn is known by its key, never by counting.
    const keyedUserSelector = ':is([data-local-conversation-user-anchor], [data-accepted-prompt-id]) [data-user-message-bubble="true"]';
    // A thought summary ("Planned the implementation") is marked as assistant text too, but carries a tone.
    const answerContainer = ':is([data-local-conversation-final-assistant="true"], [data-chatgpt-assistant-response])';
    const keyedAnswerSelector = answerContainer + ' ' +
      '[data-markdown-text-style="assistant-message"]:not([data-markdown-text-tone])';
    let sawKeyedTranscript = false;
    const keyedChat = () => sawKeyedTranscript ||= chatgpt &&
      (location.pathname.startsWith('/local/') || Boolean(document.querySelector(keyedUserSelector)));
    const latestKeyedUser = () => all(keyedUserSelector).at(-1);
    const turnId = el => el?.closest('[data-history-message-id]')?.dataset.historyMessageId ||
      el?.closest('[data-content-search-turn-key]')?.dataset.contentSearchTurnKey;
    let submittedTurnId;
    // A message as the page shows it. ChatGPT draws the markdown of your message, or some of it (Dec 2026: inline code
    // and code blocks, or the fences as typed, with addresses made links), so the comparison leaves out markdown's
    // marks and code fence lines, and the page's own buttons and icons in the bubble ("Show more").
    const fenceless = s => s.replace(/^[ \t]*(?:```|~~~).*$/gm, '');
    const shownText = el => {
      const copy = el.cloneNode(true);
      copy.querySelectorAll('button, svg, [data-markdown-copy="exclude"]').forEach(node => node.remove());
      copy.querySelectorAll('br').forEach(br => br.replaceWith('\n'));
      copy.querySelectorAll('p, div, pre, li, h1, h2, h3, h4, h5, h6, tr').forEach(block => block.append('\n'));
      return copy.textContent;
    };
    // An answer's text as the page shows it. A page in a window nobody looks at may not have drawn its newest code
    // block yet (ChatGPT, Dec 2026, in the background: the block is on the page and on screen, but innerText has
    // nothing of it), so its text is read from the page itself then.
    const isVisual = el => el.matches('img,canvas,svg');
    const answerText = el => isVisual(el) ? '' : el.innerText.trim() || (visible(el) ? shownText(el).replace(/\n{3,}/g, '\n\n').trim() : '');
    const expected = loose(fenceless(text));
    // ChatGPT (Dec 2026) puts only the opening of a long message of yours on the page, about its first 10,000
    // characters, with a "Show more" button for the rest. Its bubble then shows the start of this message, cut short.
    const SHOWN_START = 2000;
    const collapsed = el => [...el.querySelectorAll('button, [role="button"]')].some(button =>
      button.getAttribute('aria-expanded') === 'false' || /^(show|read|see) more$/i.test(button.textContent.trim()));
    // A rendered tool result can differ from the draft (e.g. code block labels).
    // Only use the paired batch ID for a complete keyed ChatGPT user bubble.
    const batch = chatgpt && /^\[WINDOWS TOOL RESULT \| chatcode-relay\/v1\]\r?\nBatch ([a-f0-9]{32})\r?\n/u.exec(text);
    const batchStart = batch && text.endsWith('End batch ' + batch[1]) && loose(batch[0]);
    const exactPrompt = el => {
      if (!el || !expected) return false;
      const body = el.matches(keyedUserSelector) && el.querySelector('[data-markdown-text-tone="user-message"]');
      const shown = loose(fenceless(shownText(body || el))).replace(/…$/u, '');
      if (batchStart && el.matches(keyedUserSelector) && shown.startsWith(batchStart) &&
          shown.endsWith('Endbatch' + batch[1])) return true;
      return shown === expected || (shown.length >= SHOWN_START && shown.length < expected.length &&
        expected.startsWith(shown) && collapsed(el));
    };
    const matchesKeyedUser = el => exactPrompt(el) && (!submittedTurnId || turnId(el) === submittedTurnId);
    const markedReplies = user => {
      if (keyedChat()) {
        const turn = user?.closest('[data-content-search-turn-key]');
        if (!turn || !matchesKeyedUser(user)) return [];
        const belongs = el => el.closest('[data-content-search-turn-key]') === turn && follows(user, el);
        const messages = all(keyedAnswerSelector, turn).filter(belongs);
        // Generated pictures can be siblings of the Markdown, or the entire answer. Do not parse
        // text or code from the surrounding container when there is no Markdown message.
        return messages.length ? messages : all(answerContainer, turn).filter(belongs)
          .flatMap(el => all('img, canvas, svg', el).filter(item => item.clientWidth >= 64 && item.clientHeight >= 40));
      }
      return all(replySelector).filter(el => follows(user, el));
    };
    const codeBlocks = parts => {
      const selector = keyedChat() ? 'pre, code[data-language]' : 'pre';
      return parts.filter(el => !isVisual(el)).flatMap(el => outermost([...el.querySelectorAll(selector)])).map(block => {
        const code = block.querySelector('code') || block;
        const lang = code.dataset.codeLanguage || code.dataset.language || (code.className.match(/language-([\w-]+)/) || [])[1] || '';
        return { lang, code: code.textContent };
      });
    };
    // The answer as chatcode reports it: the page's text, its code blocks, and the same answer as Markdown (by
    // src/markdown.js, which src/background.js loads before this) for chatcode's chat view; '' without it.
    const replyOf = (text, parts) => {
      const convert = globalThis.__chatcodeMarkdown;
      const markdown = typeof convert === 'function' ? parts.filter(el => !isVisual(el)).map(convert).filter(Boolean).join('\n\n') : '';
      return { text, code_blocks: codeBlocks(parts), markdown };
    };
    const visualsOf = parts => {
      const roots = keyedChat() ? [...new Set(parts.map(el => el.closest(answerContainer) || el))] : parts;
      return globalThis.__chatcodeVisuals?.(roots) || [];
    };
    const richReply = async (text, parts, elements) => {
      const reply = replyOf(text, parts);
      if (elements.length) {
        reply.visuals = await globalThis.__chatcodeCapture(elements);
        if (!reply.visuals.length && text === 'Visual answer') reply.text = 'Open the linked chat to see this visual.';
      }
      return reply;
    };
    // Keep the tail of this relay turn visible, including in a nested transcript with a pinned composer.
    // Remember its scroll pane in case ChatGPT temporarily removes the turn from the DOM.
    let transcript, followedTurn;
    const followTurn = (turn, input) => {
      if (!turn?.isConnected) return;
      if (turn !== followedTurn || !transcript?.contains(turn)) {
        followedTurn = turn;
        transcript = document.scrollingElement;
        for (let box = turn.parentElement; box && box !== document.documentElement; box = box.parentElement) {
          // A box clipped on one side only (overflow-x: hidden) reports overflow-y: auto without scrolling.
          if (box.clientHeight && box.scrollHeight - box.clientHeight > 1 &&
              /^(auto|scroll|overlay)$/.test(getComputedStyle(box).overflowY)) {
            transcript = box;
            break;
          }
        }
      }
      if (!transcript) return;
      const bounds = transcript === document.scrollingElement ? { top: 0, bottom: innerHeight } : transcript.getBoundingClientRect();
      const rect = turn.getBoundingClientRect();
      const draft = input?.getBoundingClientRect();
      let bottom = Math.min(innerHeight, bounds.bottom);
      if (draft && draft.height && draft.top > Math.max(0, bounds.top) && draft.left < rect.right && draft.right > rect.left) {
        bottom = Math.min(bottom, draft.top);
      }
      if (rect.bottom > bottom + 1 || rect.bottom <= Math.max(0, bounds.top)) {
        turn.scrollIntoView({ block: 'end', inline: 'nearest', behavior: 'instant' });
        const overlap = turn.getBoundingClientRect().bottom - (input?.getBoundingClientRect().top ?? Infinity);
        if (draft && bottom === draft.top && overlap > 0) transcript.scrollBy({ top: overlap, behavior: 'instant' });
      }
    };
    if (retrieve) {
      const last = keyedChat() ? latestKeyedUser() : outermost(all(userSelector)).at(-1);
      if (!exactPrompt(last)) {
        // The message never left: it waits in the message box, as typed, for someone to press Send. Sending it now
        // asks nothing twice. Only the whole message counts, alone in the box.
        const box = all(editorSelector).find(el => el.isContentEditable || el instanceof HTMLTextAreaElement);
        if (expected && box && loose(fenceless(textOf(box))) === expected) {
          return { error: "The last relay message was never sent: it is still in the chat's message box.", in_box: true };
        }
        return { error: 'The latest user message does not exactly match the last relay message. Nothing was run.' };
      }
      if (busy()) return { error: 'The chat is still answering. Try again when it has finished.' };
      const parts = outermost(markedReplies(last));
      const elements = visualsOf(parts);
      const answer = parts.map(answerText).filter(Boolean).join('\n\n') || (elements.length ? 'Visual answer' : '');
      if (!answer) return { error: 'There is no completed answer after the last relay message yet.' };
      followTurn(parts.findLast(answerText) || parts.at(-1), all(editorSelector)[0]);
      globalThis.__webAIChatDelivery = null;
      return richReply(answer, parts, elements);
    }
    // Check every selector before touching the draft: a typo fails here, with nothing typed.
    for (const [name, selector] of [['message box', editorSelector], ['reply', replySelector], ['send button', sendSelector],
      ['busy', busySelector], ['your message', userSelector]]) {
      try { document.querySelector(selector); } catch { throw new Error(`The ${name} selector for ${site} is not valid CSS: ${selector}`); }
    }
    async function waitFor(check, ms) {
      const deadline = Date.now() + ms;
      do { const value = check(); if (value) return value; await sleep(100); } while (Date.now() < deadline);
      return null;
    }
    const editorsFor = selector => all(selector).filter(el => !el.disabled && !el.readOnly &&
      (el.isContentEditable || el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement));
    const lookingSince = Date.now();
    const getEditor = () => {
      let editors = editorsFor(editorSelector);
      if (!editors.length && chatgpt) editors = editorsFor('[data-codex-composer="true"]');
      // The site's own message box selector gets a few seconds to match while the page draws, then the one text box.
      if (!editors.length && selectors.composer && Date.now() - lookingSince >= 5000) editors = editorsFor(anyEditor);
      if (editors.length > 1) throw new Error(`More than one message box matched on ${site}. Set the message box selector.`);
      return editors[0];
    };
    // A complete tool batch may have been recovered before the stop indicator disappeared.
    // Wait for the composer to become available instead of immediately rejecting its next message.
    if (submit && busy() && !await waitFor(() => !busy() || location.href !== start, 25000)) {
      fail(`${site} is still answering. No new message was sent.`, 'before-typing');
    }
    // A chat just opened in a minimized window can take a while to draw its page.
    let editor = await waitFor(getEditor, 20_000);
    if (location.href !== start) fail(`The ${site} tab changed address while waiting for the message box.`, 'before-typing');
    if (!editor) {
      const why = obstacle();
      throw new Error(`No message box found on ${site}: its page is "${(document.title.trim() || location.host).slice(0, 80)}" ` +
        `(${location.host}${location.pathname}).` + (why || ` Open the ${site} window from the taskbar to see what it shows.`));
    }
    // An empty message box may still hold blank lines (a rich-text editor's empty paragraph): replace those.
    const draft = textOf(editor).trim() ? textOf(editor) : '';
    // chatcode's own message, left unsent by an earlier run (chat sites keep an unsent draft, even for a new chat):
    // it is replaced. Anything else in the box is the user's and stays, as does a picked element ([BROWSER
    // ELEMENT]), which waits there for the user's question. src/neon.js has the same pattern.
    const LEFTOVER = /^\s*(?:#\s*)?(?:(?:CHATCODE RELAY|WIN-GEMINI-RELAY) BOOTSTRAP|\[(?:USER TASK|WINDOWS TOOL RESULT|RELAY PARSE ERROR|CHATCODE RECONNECT|SESSION CHANGE) \| (?:chatcode|win-gemini)-relay\/v1\])/;
    const leftover = submit && LEFTOVER.test(draft) ? draft : '';
    const before = leftover ? '' : draft;
    // Nothing is typed yet ("before-typing"): a watch for the answer to an earlier message goes on.
    if (submit && busy()) {
      throw Object.assign(new Error(`${site} is still answering. Wait for it to finish, then send again.`), { stage: 'before-typing' });
    }
    if (submit && before.trim()) {
      const words = before.trim().replace(/\s+/g, ' ');
      throw Object.assign(new Error(`${site}'s message box already holds text that chatcode did not type ("${words.length > 60 ? words.slice(0, 59) + '…' : words}"). ` +
        `Send or clear it in the ${site} window, then send again.`), { stage: 'before-typing' });
    }
    const codexComposer = chatgpt && editor.matches('[data-codex-composer="true"]') && editor.closest('[data-composer-footer-responsive]');
    const form = codexComposer || editor.closest('form, [data-type="unified-composer"], [data-testid="composer"]');
    const composer = form || editor.parentElement || editor;
    // ChatGPT (signed in, Dec 2026) shows a sent file as a "resource card" beside your message's bubble, not in it.
    const fileChipSelector = '[data-testid*="file"], [data-test-id*="file"], [class*="attachment"], ' +
      '[class*="file-chip"], [class~="group/file"], [class~="group/resource-card"], [aria-label^="File:" i], a[download]';
    const textFiles = images.filter(item => item.mime?.startsWith('text/'));
    const imageCount = images.length - textFiles.length;
    const hasTextFiles = chips => textFiles.every(({ name }) => chips.some(chip =>
      [chip.textContent, chip.title, chip.getAttribute('aria-label'), chip.getAttribute('download')]
        .some(label => label?.includes(name))));
    // Its message box (signed in, Dec 2026) keeps what you attach in a box of its own, above the text.
    const attachmentBox = '[data-composer-attachments]';
    const thumbnails = () => all('img[src^="blob:"], img[src^="data:image/"], img[alt^="uploaded" i], img[alt^="attachment" i], ' +
      `${attachmentBox} img`, composer);
    // ChatGPT (Dec 2026) draws each attachment's remove button ("Remove preview-….jpg") only under the pointer: it
    // counts, and works, all the same.
    const tileRemovers = () => [...composer.querySelectorAll(`${attachmentBox} button:is([aria-label^="remove" i], [aria-label*="delete" i])`)];
    const removeButtons = () => [...new Set([...all('button[aria-label*="remove" i], button[data-testid*="remove-file" i]', composer),
      ...tileRemovers()])];
    const uploading = () => all('[aria-busy="true"], [role="progressbar"], progress', composer).length > 0;
    const uploadAlert = () => all('[role="alert"]', composer).map(el => normalize(el.innerText)).find(Boolean) || '';
    // chatcode's own attachments, left in the box with its unsent message (or alone): its pictures are named
    // preview-<id>.jpg and its long outputs tool_results_<time>.txt. They go, as the message does. Anyone else's stay.
    const OWN_FILE = /^remove\s+(?:preview-[0-9a-f]{32}\.jpe?g|tool_(?:results|output)_[\w.-]+\.txt)$/i;
    const ownLeftovers = tileRemovers();
    if (chatgpt && submit && (leftover || !draft.trim()) && ownLeftovers.length &&
        ownLeftovers.every(button => OWN_FILE.test((button.getAttribute('aria-label') || '').trim()))) {
      for (const button of ownLeftovers) button.click();
      await waitFor(() => !thumbnails().length && !removeButtons().length, 5000);
    }
    if ((submit || images.length) && ([...composer.querySelectorAll('input[type=file]')].some(el => el.files.length) ||
        (chatgpt && (thumbnails().length || removeButtons().length)))) {
      throw new Error(`${site}'s message box already has an attachment. Send or remove it in the ${site} window, then send again.`);
    }
    if (images.length && !form) fail('Could not identify the ChatGPT composer for image upload.');

    // Your message on the page. Long messages may show collapsed, and some sites label them ("You said:"), so
    // their opening identifies them.
    const opening = loose(text).slice(0, 60);
    const firstLine = loose(text.split('\n').find(line => line.trim()) || '').slice(0, 24);
    const matchesPrompt = el => keyedChat() ? matchesKeyedUser(el) : loose(el.innerText).includes(opening);
    // Without the site's own marking: each place the page shows the message's first line, widened to the
    // element that holds its opening. The message box and the copy some sites keep beside it to size it do not
    // count, nor does navigation. (Hidden-from-screen-readers does not mean hidden: a modal dialog, such as a
    // cookie notice, marks the whole page behind it aria-hidden.)
    const shownCopies = () => {
      if (!firstLine) return [];
      const found = [];
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (node.data.length < firstLine.length || !loose(node.data).includes(firstLine)) continue;
        let el = node.parentElement;
        if (!el || composer.contains(el) || el.closest('nav, aside, [role="navigation"], [contenteditable="true"], textarea, script, style') ||
          !visible(el)) continue;
        for (let up = 0; el && el !== document.body && !matchesPrompt(el) && up < 8; up++) el = el.parentElement;
        if (el && el !== document.body && matchesPrompt(el) && !el.contains(editor)) found.push(el);
      }
      return found.filter(el => !found.some(other => other !== el && el.contains(other)));
    };
    // A site may mark both a turn and the message inside it (ChatGPT's own pages differ signed in and out).
    const userCount = () => keyedChat() ? all(keyedUserSelector).length : outermost(all(userSelector)).length;
    const oldReplies = all(replySelector).length, oldUsers = userCount();
    const oldCopies = keyedChat() ? 0 : shownCopies().length;
    // A page may show the message twice, as in a list of chats titled by their first message: the copy in the
    // conversation is the one closest to the message box.
    const depth = el => { let d = 0; for (let a = el; a; a = a.parentElement) d++; return d; };
    const nearEditor = el => { let a = el; while (a && !a.contains(editor)) a = a.parentElement; return a ? depth(a) : 0; };
    // This message's turn found by its whole text: your last turn on the page, drawn since the message was sent, provided
    // it holds the whole message (a turn may add a label, or its attachments). Unlike userTurns, below, it does not
    // count on the turns before it still being drawn.
    const whole = loose(text);
    const promptTurn = () => {
      if (keyedChat()) {
        const last = newKeyedUser();
        return matchesKeyedUser(last) ? last : null;
      }
      const marked = outermost(all(userSelector));
      const last = marked.at(-1) ||
        shownCopies().reduce((best, el) => !best || nearEditor(el) >= nearEditor(best) ? el : best, null);
      return last && !earlier.has(last) && whole && loose(last.innerText).includes(whole) ? last : null;
    };
    // Set once the watch has looked again for this message and found it by its whole text (recheck, below).
    let anchored = false;
    // This message as the page shows it, once sent: the site's marking for your messages, or else its text.
    // One look at the page serves every check made at the same moment.
    let seen = null, seenAt = 0;
    const userTurns = () => {
      if (seen && Date.now() - seenAt < 50) return seen;
      seenAt = Date.now();
      if (keyedChat()) {
        const last = newKeyedUser();
        return seen = last ? [last] : [];
      }
      const marked = outermost(all(userSelector)).slice(oldUsers);
      if (marked.length) return seen = marked;
      const copies = shownCopies().slice(oldCopies);
      if (copies.length) return seen = [copies.reduce((best, el) => nearEditor(el) >= nearEditor(best) ? el : best)];
      const found = anchored && promptTurn();
      return seen = found ? [found] : [];
    };

    const value = before ? before + '\n\n' + text : text;
    editor.focus();
    if (editor.isContentEditable) {
      const range = document.createRange();
      range.selectNodeContents(editor);
      if (before) range.collapse(false);
      const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range);
      document.execCommand('insertText', false, (before ? '\n\n' : '') + text);
    } else {
      try { editor.setSelectionRange(before.length, editor.value.length); } catch { /* a box without a caret */ }
      if (!document.execCommand('insertText', false, (before ? '\n\n' : '') + text) || textOf(editor) !== value) {
        // A text box that ignores insertText takes the value directly, as typing would leave it.
        const proto = editor instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(proto, 'value').set.call(editor, value);
        editor.dispatchEvent(new Event('input', { bubbles: true }));
      }
    }
    const richEditor = editor.isContentEditable;
    const expectedDraft = normalize(value);
    const matchesDraft = (box, actual) => {
      if (actual === expectedDraft) return true;
      if (!chatgpt || !richEditor || !submit || before) return false;
      // Check the editor's paragraphs directly if rendered line breaks differ.
      // Keep every character, including any invisible markers in the original.
      const copy = box.cloneNode(true);
      copy.querySelectorAll('br').forEach(br => br.replaceWith('\n'));
      copy.querySelectorAll('p, div, pre, li').forEach(block => block.append('\n'));
      const plain = copy.textContent;
      return normalize(plain) === expectedDraft || (!/[\u200b\ufeff]/u.test(value) &&
        normalize(plain.replace(/[\u200b\ufeff]/gu, '')) === expectedDraft);
    };
    const draftProblem = () => {
      if (location.href !== start) return 'the tab changed address';
      const current = getEditor();
      if (!current) return 'the message box disappeared';
      // ChatGPT can rebuild its rich-text editor after input. Only follow a replacement
      // inside the original composer, and only after checking the entire draft.
      if (current !== editor && (!chatgpt || editor.isConnected || !composer.contains(current) ||
          !richEditor ||
          !current.isContentEditable || current.matches('[data-codex-composer="true"]') !== editor.matches('[data-codex-composer="true"]'))) {
        return 'the message box changed';
      }
      const actual = normalize(textOf(current));
      if (!matchesDraft(current, actual)) {
        let i = 0;
        while (i < actual.length && actual[i] === expectedDraft[i]) i++;
        const kind = i === actual.length ? 'end' : /\s/u.test(actual[i]) ? 'space' :
          /\p{Cf}/u.test(actual[i]) ? 'format' : 'visible';
        return `the draft changed (${actual.length} of ${expectedDraft.length} normalized characters, ${kind} at ${i})`;
      }
      editor = current;
      return '';
    };
    const ownsDraft = () => !draftProblem();
    if (!ownsDraft()) fail(`${site}'s message box did not take the whole message.`);
    const imagesReady = () => {
      if (!images.length) return true;
      const thumbs = thumbnails(), buttons = removeButtons(), chips = all(fileChipSelector, composer);
      const namedFilesReady = hasTextFiles([...chips, ...buttons]);
      const count = Math.max(thumbs.length + (namedFilesReady ? textFiles.length : 0), buttons.length, chips.length);
      // A tile may draw its picture more than once (a blurred backdrop behind it): no fewer pictures than images.
      return count >= images.length &&
        (!imageCount || !thumbs.length || (thumbs.length >= imageCount && thumbs.every(img => img.complete && img.naturalWidth))) &&
        (namedFilesReady || buttons.length >= images.length) && !uploading() && !uploadAlert();
    };
    // What the box shows of the attachments, for an error that says why they were not confirmed.
    const attachmentState = tried => {
      const pictures = thumbnails(), drawn = pictures.filter(img => img.complete && img.naturalWidth).length;
      const shown = Math.max(pictures.length, removeButtons().length, all(fileChipSelector, composer).length);
      return `it shows ${shown} of ${images.length}` + (pictures.length ? ` (${drawn} of ${pictures.length} pictures drawn)` : '') +
        (uploading() ? ', still uploading' : '') + (uploadAlert() ? `, and says "${uploadAlert().slice(0, 120)}"` : '') +
        ` (tried: ${tried.join(', then ') || 'nothing'})`;
    };
    // A message that cannot go with its attachments is taken back out of the box, as src/neon.js does for Gemini: the
    // files chatcode attached (the box held none before) and the text it typed, when the box shows just that. Stage
    // "attachments" tells chatcode the box is empty again, so it may send the message without the files.
    const editorNow = () => { try { return getEditor(); } catch { return null; } };
    const takeBack = async why => {
      for (const button of removeButtons()) button.click();
      await waitFor(() => !thumbnails().length && !removeButtons().length, 3000);
      const live = editorNow();
      if (live && !before && normalize(textOf(live)) === expectedDraft) {
        live.focus();
        if (live.isContentEditable) {
          const range = document.createRange();
          range.selectNodeContents(live);
          const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range);
          document.execCommand('delete');
        } else if (!document.execCommand('selectAll') || !document.execCommand('delete') || live.value) {
          Object.getOwnPropertyDescriptor(Object.getPrototypeOf(live), 'value').set.call(live, '');
          live.dispatchEvent(new Event('input', { bubbles: true }));
        }
      }
      await sleep(300);
      const box = editorNow() || live;
      const cleared = Boolean(box) && !textOf(box).trim() && !thumbnails().length && !removeButtons().length;
      const error = new Error(`${why}. ` + (cleared ? 'chatcode took its message back out of the message box.'
        : `Check the message box in the ${site} window, remove what chatcode left there, then send again.`) + obstacle());
      if (cleared) error.stage = 'attachments';
      throw error;
    };
    let attachedBy = ''; // the way of attaching that worked, for chatcode's log
    if (images.length) {
      const files = () => {
        const transfer = new DataTransfer();
        for (const { name, data, mime } of images) {
          const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
          transfer.items.add(new File([bytes], name, { type: mime || 'image/jpeg' }));
        }
        return transfer;
      };
      // Whether a file input takes these files: by its accept list ("image/*", "image/png", ".txt"), or any without one.
      const accepts = input => {
        const kinds = input.accept.split(',').map(kind => kind.trim().toLowerCase()).filter(Boolean);
        return !kinds.length || images.every(({ name, mime = 'image/jpeg' }) => kinds.some(kind =>
          kind.startsWith('.') ? name.toLowerCase().endsWith(kind) : kind.endsWith('/*') ? mime.startsWith(kind.slice(0, -1)) : kind === mime));
      };
      let fileInput = null;
      // Ways to attach the files, in order: paste them, as Ctrl+V does; put them in the page's own file input, as its
      // "Attach files" dialog does; drop them on the message box. ChatGPT's new message box (Dec 2026) ignored a pasted
      // picture. Each next way is tried only when the box shows nothing new after the one before, so no file goes twice.
      // Each returns false when it cannot be tried here. (A page that takes a paste or a drop cancels the event.)
      const ways = [
        ['paste', () => {
          editor.dispatchEvent(new ClipboardEvent('paste', { clipboardData: files(), bubbles: true, cancelable: true }));
          return true;
        }],
        ['file input', () => {
          fileInput = [...composer.querySelectorAll('input[type=file]')]
            .filter(el => !el.disabled && !el.hasAttribute('capture') && (el.multiple || images.length === 1) && accepts(el))
            .sort((a, b) => Number(!a.accept) - Number(!b.accept))[0] || null;
          if (!fileInput) return false;
          fileInput.files = files().files;
          fileInput.dispatchEvent(new Event('input', { bubbles: true }));
          fileInput.dispatchEvent(new Event('change', { bubbles: true }));
          return true;
        }],
        ['drop', () => {
          const data = files();
          for (const type of ['dragenter', 'dragover', 'drop']) {
            editor.dispatchEvent(new DragEvent(type, { dataTransfer: data, bubbles: true, cancelable: true }));
          }
          return true;
        }],
      ];
      // How much the box shows of anything attached: more than before tells that a way of attaching worked.
      const signs = () => thumbnails().length + removeButtons().length + all(fileChipSelector, composer).length +
        all(`${attachmentBox} *`, composer).length;
      // ChatGPT (Dec 2026) turns its uploads off: its file inputs are disabled, and a pasted or dropped file is ignored.
      // That can last a moment after an answer, or long after it, with no stop button showing (after dozens of
      // pictures in an hour, live: its upload limit, it seems). A short wait, then the message goes without its files
      // rather than trying ways that cannot work.
      const uploadInputs = () => [...composer.querySelectorAll('input[type=file]')].filter(el => !el.hasAttribute('capture'));
      const uploadsOff = () => chatgpt && uploadInputs().length > 0 && uploadInputs().every(el => el.disabled);
      if (uploadsOff()) await waitFor(() => !ownsDraft() || !uploadsOff(), 8000);
      if (uploadsOff()) {
        await takeBack(`${site} has turned its file uploads off (its upload buttons are disabled; its upload limit may ` +
          'have been reached)');
      }
      const baseline = signs(), attachedFrom = Date.now(), tried = [];
      for (const [way, attach] of ways) {
        if (attach() === false) continue;
        tried.push(way);
        // The box shows something of the files within moments, in a hidden window too: the waits here have the page
        // draw (src/neon-page.js).
        if (await waitFor(() => !ownsDraft() || signs() > baseline, 5000)) break;
      }
      if (tried.at(-1) === 'drop' && signs() <= baseline) {
        editor.dispatchEvent(new DragEvent('dragleave', { dataTransfer: new DataTransfer(), bubbles: true }));
      }
      // Uploads take a while: the box shows each file at once, and marks it ready when it is on the site.
      if (signs() > baseline) {
        await waitFor(() => !ownsDraft() || imagesReady(), Math.max(5000, 40_000 - (Date.now() - attachedFrom)));
      }
      if (fileInput) {
        try { fileInput.value = ''; } catch { /* the page took the input away */ }
      }
      if (!ownsDraft() || !imagesReady()) await takeBack(`${site} did not take all the attachments: ${attachmentState(tried)}`);
      attachedBy = tried.at(-1);
    }
    if (!submit) return { submitted: false, chat_path: start, image_count: images.length, ...(attachedBy ? { attached_by: attachedBy } : {}) };
    // Some sites take a moment to notice the draft: a send pressed at once may send nothing (Grok, Dec 2026).
    await sleep(500);

    // The send button: the site's own, else a submit or "Send" button around the message box, else Enter.
    const waitedFrom = Date.now();
    const sendButtons = () => {
      if (codexComposer) return all(anySend, codexComposer);
      if (selectors.send) {
        const given = all(selectors.send);
        if (given.length || Date.now() - waitedFrom < 1000) return given;
      }
      const form = editor.closest('form');
      if (form) return all(anySend, form);
      let el = editor;
      for (let up = 0; up < 6 && el.parentElement; up++) {
        el = el.parentElement;
        if (all(anySend, el).length) return all(anySend, el);
      }
      return [];
    };
    // Uploads can go on after the box first showed every file ready: ChatGPT may mark them busy again while they go to
    // its site, with Send already on. The files must have looked ready for a moment, then, when Send is pressed.
    let readySince = 0;
    const settled = () => {
      if (!imagesReady()) { readySince = 0; return false; }
      readySince ||= Date.now();
      return Date.now() - readySince >= 1500;
    };
    const send = await waitFor(() => {
      // Resolve a remounted editor before looking for its form and send button.
      if (chatgpt && !editor.isConnected && !ownsDraft()) return null;
      const buttons = sendButtons();
      if (buttons.length > 1) throw new Error(`More than one send button matched on ${site}. Set the send button selector.`);
      // No send button at all: most chats send on Enter.
      if (!codexComposer && !images.length && !buttons.length && Date.now() - waitedFrom >= 1000) return 'enter';
      if (images.length && !settled()) return null;
      return buttons.find(el => !el.disabled && el.getAttribute('aria-disabled') !== 'true');
    }, images.length ? 45_000 : codexComposer ? 15_000 : 4000);
    const problem = draftProblem();
    if (problem) fail(`Could not confirm the full draft on ${site} because ${problem}.`);
    if (!imagesReady()) await takeBack(`${site} no longer shows all attachments ready to send: ${attachmentState([attachedBy])}`);
    if (busy()) fail(`${site} started answering before the draft could be sent.`);
    if (!send) fail(`${site}'s send button did not become available for the draft.`);
    // A guessed answer is new: a footer that was already there is not one.
    const earlier = new WeakSet(document.body.querySelectorAll('*'));
    // Virtualized history can remount an old bubble as a new DOM node. Keep the submitted message's identity, too.
    const previousTurnIds = new Set(chatgpt ? Array.from(document.querySelectorAll(keyedUserSelector), turnId).filter(Boolean) : []);
    const newKeyedUser = () => {
      const last = latestKeyedUser();
      if (!last) return null;
      const id = turnId(last);
      if (id ? previousTurnIds.has(id) : earlier.has(last)) return null;
      if (!submittedTurnId && exactPrompt(last)) submittedTurnId = id;
      return last;
    };
    // Only watch the reply to this submission. History and unrelated conversations stay in the tab.
    globalThis.__webAIChatDelivery = deliveryId;
    if (send === 'enter') {
      for (const type of ['keydown', 'keypress', 'keyup']) {
        editor.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));
      }
    } else {
      send.click();
    }

    // Whether the tab shows this conversation: this message as its one new turn, at the conversation's address. A
    // new chat gets its own address once its message is in, and the address may change more than once as the site
    // sets the chat up (ChatGPT, Dec 2026): a new address on the same site, showing this message, is the
    // conversation's own. The page may show the message twice for a while, all the more in a minimized window
    // (ChatGPT, Dec 2026): copies of it are still this conversation. Another message of yours is not.
    let conversationUrl = start;
    // Why the tab does not show this conversation now, or '' when it does.
    const away = () => {
      const users = userTurns();
      const other = users.find(el => !matchesPrompt(el));
      if (other) return `it shows another message of yours ("${normalize(other.innerText).slice(0, 60)}")`;
      if (location.href === conversationUrl) return '';
      if (location.origin !== new URL(start).origin) return `the tab went to ${location.host}`;
      const previousPath = new URL(conversationUrl).pathname;
      if (chatgpt && previousPath.startsWith('/local/') && previousPath !== location.pathname) return `it went to ${location.pathname}`;
      if (!users.length) return `it went to ${location.pathname} without showing your message`;
      conversationUrl = location.href;
      return '';
    };
    const showsConversation = () => !away();
    const answerLike = el => !earlier.has(el) && visible(el) && el.innerText.trim() && !el.contains(editor) && !matchesPrompt(el);
    // A message's own caption, shown with it before any answer: "just now", "10:31 PM", "Edited", "Copy".
    const caption = el => /^(\d{1,2}:\d{2}(\s?[ap]\.?m\.?)?|just now|now|edited|today|yesterday|\d+\s?(s|sec|m|min|h|hr|d)s?( ago)?|copy|edit|retry)$/i
      .test(el.innerText.trim());
    // The last guess: the new elements right after your message's turn, with the turn's own tag (an <li> after an
    // <li>). Going up from the message, the first level with them is the turn.
    const turnAfter = user => {
      for (let turn = user, up = 0; turn.parentElement && up < 12; turn = turn.parentElement, up++) {
        const next = [];
        for (let el = turn.nextElementSibling; el && !el.contains(editor); el = el.nextElementSibling) {
          if (el.tagName === turn.tagName && answerLike(el) && !caption(el)) next.push(el);
        }
        if (next.length) return next;
        if (turn.parentElement.contains(editor)) break;
      }
      return [];
    };
    // Every reply below `user`, your message's turn (a turn may have several parts), and whether they were guessed
    // from the page rather than found by the site's reply selector. Without the turn: the replies new since sending.
    const repliesAfter = user => {
      if (keyedChat()) return { replies: markedReplies(user), guessed: false };
      const marked = user ? markedReplies(user) : all(replySelector).slice(oldReplies);
      if (marked.length || !user) return { replies: marked, guessed: false };
      for (const guess of guessedReplies) {
        const replies = outermost(all(guess).filter(el => follows(user, el) && answerLike(el) &&
          !el.closest('nav, aside, [role="navigation"]')));
        if (replies.length) return { replies, guessed: true };
      }
      return { replies: turnAfter(user), guessed: true };
    };
    // This message's answer. Whether the last answer found was guessed from the page.
    let guessed = false;
    const newReplies = () => {
      const found = repliesAfter(userTurns().at(-1));
      guessed = found.guessed;
      return found.replies.length ? found.replies : null;
    };
    // A site may replace the composer or clear its draft before rendering the new user turn.
    // Require corroborating evidence: a cleared draft alone does not prove that the message was sent.
    const draftCleared = () => { const current = getEditor(); return Boolean(current && !textOf(current).trim()); };
    const accepted = await waitFor(() => {
      if (!showsConversation()) return null;
      if (userTurns().some(matchesPrompt)) return 'user-turn';
      if (draftCleared() && newReplies()) return 'new-reply';
      if (draftCleared() && busy()) return 'cleared-draft-and-busy';
      return null;
    }, 30000);
    if (!accepted) {
      fail(send === 'enter'
        ? `${site} did not show the message as sent: no send button was found, and Enter did not send it. Set the send button selector, or check the chat.`
        : `${site} did not show the message as sent. Check the chat before sending it again.`,
        'acceptance');
    }
    let attachmentsUnconfirmed = false;
    if (images.length) {
      const uploaded = 'img[src^="blob:"], img[src^="data:image/"], img[alt*="uploaded" i], ' +
        'img[alt*="image" i], img[alt*="attachment" i], img[src*="/estuary/"], img[src*="oaiusercontent.com/"]';
      const posted = await waitFor(() => showsConversation() && userTurns().filter(matchesPrompt).some(turn => {
        const container = turn.closest('[data-local-conversation-user-anchor], [data-accepted-prompt-id], article, ' +
          '[data-testid^="conversation-turn-"]') || turn;
        const photos = all(uploaded, container).filter(img => img.complete && img.naturalWidth > 0);
        return hasTextFiles(all(fileChipSelector, container)) && (!imageCount || photos.length >= imageCount);
      }), 10_000);
      // The message is in the conversation either way, so its answer is watched for: an error now would leave that answer
      // unread, and the chat says so itself if it cannot see a file. chatcode tells the user.
      attachmentsUnconfirmed = !posted;
    }
    // The answer ({ text, code_blocks }), or why none is coming ({ error }).
    const report = data => {
      // The user may have sent a different turn while this answer's images were being encoded.
      if (globalThis.__webAIChatDelivery !== deliveryId) return;
      return chrome.runtime.sendMessage({ type: 'wg:chat-reply', delivery_id: deliveryId, chat_path: location.href, ...data });
    };
    // What this watch sees while it waits, for chatcode's chat view: how much answer there is so far, and whether the
    // site still shows that it is answering.
    const progress = data => chrome.runtime.sendMessage({ type: 'wg:chat-progress', delivery_id: deliveryId, chat_path: location.href, ...data })
      .catch(() => {});
    const noAnswerHint = selectors.reply ? ` Check its reply selector: ${selectors.reply}` :
      ' If it did answer, choose "Other website…" with its address, and set the reply selector under Page selectors.';
    // What the site says when it drops a turn, such as "Sign in to continue". Not the sidebar's own news, such as
    // ChatGPT's "Loading chats" while it adds a new chat to its list.
    const alerts = () => all('[role="alert"], [role="status"], [aria-live="assertive"]')
      .filter(el => !el.closest('nav, aside, [role="navigation"]'))
      .map(el => el.innerText.trim().split('\n')[0]).filter(line => line && !/^loading\b/i.test(line)).slice(0, 2)
      .map(line => ` ${site} says: "${line.slice(0, 120)}".`).join('');
    // A site that refuses a message takes it out of the conversation (signed-out ChatGPT puts it back in the message
    // box). But a turn gone from the page is weak evidence of that: a page nobody looks at may stop drawing its
    // conversation (ChatGPT in a minimized window, Dec 2026). So before the watch gives up, it looks again. In a
    // ChatGPT tab it scrolls the conversation to its end once for this message, on screen or not, as it keeps the
    // newest answer in view anyway. Then it gives the page a few seconds to draw. It carries on only when
    // this conversation shows this very message, by its whole text, with an answer below it. Otherwise it pauses:
    // chatcode then waits for the user and sends nothing again. Either way chatcode's log gets what the page showed
    // before and after (wg:chat-recheck).
    const RECHECK_MS = 5000;
    let scrolledOnce = false;
    // What the page shows of this message now. Its turn and its answer must both be new since it was sent.
    const look = () => {
      const turn = promptTurn();
      let inBox = false;
      try {
        const box = getEditor();
        inBox = Boolean(box && whole && loose(textOf(box)).includes(whole));
      } catch {
        // more than one message box: neither holds it for sure
      }
      return {
        prompt: Boolean(turn),
        reply: Boolean(turn) && repliesAfter(turn).replies.some(el => !earlier.has(el) && answerText(el)),
        here: !away(), busy: busy(), in_box: inBox, turns: userCount(),
      };
    };
    // Prefer the pane that held our turn. Only a hidden tab falls back to looking elsewhere for the conversation.
    const scrollToEnd = () => {
      const page = document.scrollingElement;
      let box = transcript?.isConnected ? transcript : null;
      if (!box && document.hidden) box = [page, ...document.body.querySelectorAll('*')].filter(el => el &&
        el.scrollHeight - el.clientHeight > 1 && !composer.contains(el) && !el.isContentEditable &&
        !(el instanceof HTMLTextAreaElement) && !el.closest('nav, aside, [role="navigation"]') &&
        (el === page || /^(auto|scroll|overlay)$/.test(getComputedStyle(el).overflowY)))
        .reduce((best, el) => !best || el.scrollHeight > best.scrollHeight ? el : best, null);
      if (!box) return false;
      box.scrollTop = box.scrollHeight;
      // A hidden tab draws no frames, so the page would hear of the scroll only once someone looks: tell it now.
      (box === page ? document : box).dispatchEvent(new Event('scroll', { bubbles: box === page }));
      return true;
    };
    const noteRecheck = data => chrome.runtime.sendMessage({ type: 'wg:chat-recheck', delivery_id: deliveryId,
      chat_path: location.href, ...data }).catch(() => {});
    // '' when the watch carries on, else why it paused.
    const recheck = async () => {
      const before = look(), hidden = document.hidden, started = Date.now();
      let scrolled = false;
      if (chatgpt && before.here && !scrolledOnce) {
        scrolledOnce = true;
        scrolled = scrollToEnd();
      }
      let after;
      do {
        await sleep(300);
        after = look();
      } while (!(after.prompt && after.reply && after.here) && Date.now() - started < RECHECK_MS &&
        globalThis.__webAIChatDelivery === deliveryId && globalThis.__webAIChatFinish !== deliveryId);
      const resumed = after.prompt && after.reply && after.here;
      noteRecheck({ outcome: resumed ? 'resumed' : 'paused', hidden, scrolled, waited_ms: Date.now() - started,
        turns_at_send: oldUsers, before, after });
      if (resumed) {
        anchored = true;
        seen = null; // userTurns looks again, now also by the whole text
        return '';
      }
      const why = away(), end = scrolled ? ', even scrolled to the end of the conversation' : '';
      const lost = why ? `${site} left the conversation before it answered: ${why}`
        : after.in_box ? `${site} took the message back without answering: it is in the message box again`
        : after.prompt ? `${site} shows the message but no answer to it${after.busy ? ' yet' : ''}${end}`
        : `${site} no longer shows the message${end}`;
      return `${lost}.${alerts()}${obstacle()}`;
    };
    const watch = async () => {
      // Whether a watch still runs for this delivery, for "Use the answer so far" (src/background.js).
      globalThis.__webAIChatWatching = deliveryId;
      try {
        await watchUntilAnswered();
      } finally {
        if (globalThis.__webAIChatWatching === deliveryId) globalThis.__webAIChatWatching = null;
      }
    };
    const watchUntilAnswered = async () => {
      // A long answer, such as whole files written out (ChatGPT, Dec 2026), can take more than 10 minutes. After 10
      // minutes the watch goes on while the page still works on it (its answer grows, or it shows a stop button),
      // and stops once it has made no progress for 2 minutes, or after an hour. Either way chatcode then looks for
      // the answer below the message from time to time (timed_out), rather than taking the message as dropped.
      const started = Date.now(), deadline = started + 10 * 60_000, lastChance = started + 60 * 60_000;
      let previous = '', since = Date.now(), quiet = Date.now(), shown = false, gone = 0, told = '', toldAt = 0, toldText = '';
      let completeBatch = '', completeSince = 0, lastVisuals = [], visualCount = 0;
      let awaySince = 0;
      while (globalThis.__webAIChatDelivery === deliveryId) {
        if (Date.now() > deadline && (Date.now() - since >= 2 * 60_000 || Date.now() > lastChance)) {
          const minutes = Math.round((Date.now() - started) / 60_000);
          await report({ error: `${site} did not finish an answer within ${minutes} minutes.`, timed_out: true });
          return;
        }
        // Pages re-render as they settle (a new chat's page may show the message twice, or not at all, for a moment),
        // so only a conversation gone for 5 seconds counts as left.
        const why = away(), here = !why;
        if (here) {
          awaySince = 0;
        } else {
          awaySince ||= Date.now();
          if (Date.now() - awaySince >= 5000) {
            await report({ error: `${site} left the conversation before it answered: ${why}.${alerts()}${obstacle()}` });
            return;
          }
        }
        // Pages re-render while they settle, so only a turn gone for 3 seconds counts, and then the watch looks
        // again before it stops (recheck, above).
        if (userTurns().length) {
          shown = true;
          gone = 0;
        } else if (shown && !newReplies()) {
          gone ||= Date.now();
          if (Date.now() - gone >= 3000) {
            const lost = await recheck();
            if (globalThis.__webAIChatDelivery !== deliveryId) return;
            if (lost && globalThis.__webAIChatFinish !== deliveryId) {
              await report({ error: lost, paused: true });
              return;
            }
            gone = 0;
          }
        }
        const parts = newReplies() || [];
        const elements = guessed ? [] : visualsOf(parts);
        const answer = parts.map(answerText).filter(Boolean).join('\n\n') || (elements.length ? 'Visual answer' : '');
        // Keep the newest answer (or, before it, the message) in view. Scrolling must never end the watch: an error
        // here, such as two message boxes after the page redraws, would leave the answer unreported.
        if (showsConversation()) {
          try {
            const latest = parts.findLast(answerText) || parts.at(-1) || userTurns().findLast(matchesPrompt);
            followTurn(latest, composer.isConnected ? composer : getEditor());
          } catch {
            // the next pass tries again
          }
        }
        const working = busy();
        // "Use the answer so far" in chatcode's chat view: take what the page shows now, finished or not.
        if (globalThis.__webAIChatFinish === deliveryId && (here || !answer)) {
          await report(answer ? await richReply(answer, parts, elements)
            : { error: `Found no answer from ${site} on its page.${noAnswerHint}${alerts()}${obstacle()}` });
          return;
        }
        // A complete, stable relay code block can outlast a stuck streaming indicator.
        // Never treat arbitrary JSON, guessed page content or a partial block as a tool batch.
        const batches = !guessed && here && userTurns().some(matchesPrompt) ? codeBlocks(parts).filter(block => {
          try {
            const value = JSON.parse(block.code);
            return ['chatcode-relay/v1', 'win-gemini-relay/v1'].includes(value?.protocol) &&
              typeof value.session === 'string' && value.session.length > 0 &&
              Array.isArray(value.tool_calls) && value.tool_calls.length > 0 &&
              value.tool_calls.every(call => call && typeof call.tool === 'string' && call.tool.length > 0 &&
                call.args && typeof call.args === 'object' && !Array.isArray(call.args));
          } catch { return false; }
        }) : [];
        const batch = batches.length === 1 && codeBlocks(parts).length === 1 ? batches[0].code : '';
        if (batch !== completeBatch || answer !== previous) { completeBatch = batch; completeSince = Date.now(); }
        if (working && batch && Date.now() - completeSince >= 8000) {
          await report(await richReply(answer, parts, elements));
          return;
        }
        if (answer !== previous || working || visualCount !== elements.length) {
          previous = answer; visualCount = elements.length; since = Date.now();
        }
        if (answer || working) quiet = Date.now();
        if (!answer && Date.now() - quiet >= 3 * 60_000) {
          // Nothing on the page looks like an answer, and nothing says one is coming.
          await report({ error: `Found no answer from ${site} on its page within 3 minutes.${noAnswerHint}${alerts()}${obstacle()}` });
          return;
        }
        if (answer && here && Date.now() - since >= 3000) {
          // Guessing from the page, a site's "Sign up to continue" box looks like an answer: it has the buttons.
          const wall = guessed && parts.some(el => [...el.querySelectorAll('a, button, [role="button"]')]
            .some(button => /^(sign|log) ?(in|up)\b/i.test(button.innerText.trim())));
          if (wall) {
            await report({ error: `${site} asks you to sign in instead of answering ("${answer.split('\n')[0].slice(0, 80)}"): ` +
              `sign in to ${site} in Chrome, then start a new chat.` });
            return;
          }
          await report(await richReply(answer, parts, elements));
          return;
        }
        // Tell chatcode what the page shows: at once when that changes, the answer so far at most every second, and
        // at least every 2 seconds, which also says the watch still runs. chatcode keeps the last answer it was told,
        // so it can use that even if this page stops answering.
        const state = `${working}|${Boolean(answer)}|${guessed}`, changed = answer !== toldText;
        if (state !== told || (changed && Date.now() - toldAt >= 1000) || Date.now() - toldAt >= 2000) {
          told = state;
          toldAt = Date.now();
          toldText = answer;
          const update = changed ? replyOf(answer, parts) : {};
          if (elements.length || lastVisuals.length) {
            const visuals = elements.length ? await globalThis.__chatcodeCapture(elements, true) : [];
            if (visuals.length !== lastVisuals.length || visuals.some((src, i) => src !== lastVisuals[i])) {
              update.visuals = lastVisuals = visuals;
            }
          }
          progress({ chars: answer.length, busy: working, guessed: guessed && Boolean(answer),
            ...update });
        }
        await sleep(300);
      }
    };
    watch().catch(() => {}); // The extension or tab may have closed during generation.
    // The leftover message that was replaced, for the terminal to mention.
    return { submitted: true, chat_path: location.href, image_count: images.length,
      ...(leftover ? { cleared_draft: leftover.trim().slice(0, 200) } : {}), ...(attachedBy ? { attached_by: attachedBy } : {}),
      ...(attachmentsUnconfirmed ? { attachments_unconfirmed: true } : {}) };
  } catch (error) {
    return { error: error.message || String(error), ...(error?.stage ? { stage: error.stage } : {}) };
  }
}
