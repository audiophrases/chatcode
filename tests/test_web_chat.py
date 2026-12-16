"""Exercise the unpacked extension against a local, non-Gemini single-page chat."""

import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image
from playwright.sync_api import sync_playwright

from win_gemini_cli.autopilot import ChatAutopilot
from win_gemini_cli.bridge import BRIDGE_PORT_COUNT, BridgeError, BrowserBridge
from win_gemini_cli.chat_targets import BUILT_IN, custom_target
from win_gemini_cli.models import ExecutionContext, ToolCall, ToolCallOutcome
from win_gemini_cli.protocol import prepare_tool_results

SELECTORS = {"reply": ".answer", "send": "#post", "user": ".my-message"}


# Pages laid out unlike any site chatcode knows, for chats picked with no selectors at all.
# "plain": no send button (Enter sends), unmarked turns, the answer in a markdown block while a Stop button shows,
# the message repeated as the chat's title in a side list, and a "prose" footer that was there all along.
PLAIN_PAGE = b"""<!doctype html><div id="side"></div>
    <main><div id="thread"></div><div class="prose">The bot can make mistakes.</div>
    <div class="composer"><div class="box"><textarea id="editor"></textarea></div></div></main>
    <script>editor.addEventListener('keydown', e => {
        if (e.key !== 'Enter' || e.shiftKey) return;
        e.preventDefault();
        const text = editor.value; editor.value = '';
        const title = document.createElement('p'); title.textContent = text; side.append(title);
        const mine = document.createElement('div'); mine.innerHTML = '<span>You said</span><p></p>';
        mine.querySelector('p').textContent = text; thread.append(mine);
        const stop = document.createElement('button'); stop.setAttribute('aria-label', 'Stop');
        document.querySelector('.composer').append(stop);
        setTimeout(() => {
            const answer = document.createElement('div');
            answer.innerHTML = '<div class="md-markdown"><p></p><pre><code class="language-json"></code></pre></div><div>Copy</div>';
            answer.querySelector('p').textContent = 'Got ' + text.length + ' characters.';
            answer.querySelector('code').textContent = '{"ok": true}';
            thread.append(answer);
        }, 400);
        // "stuck": like a site whose stop button outlasts its answer.
        if (!location.pathname.includes('stuck')) setTimeout(() => stop.remove(), 1200);
    });</script>"""
# "turns": like Grok, each turn an element with role=article, a rich-text message box, and a send button outside
# any form; a new chat gets its own address.
TURNS_PAGE = b"""<!doctype html><main><section id="thread"></section>
    <div class="bar"><div class="ProseMirror" contenteditable="true" role="textbox" id="editor"></div>
    <button type="submit" aria-label="Send" id="go">Up</button></div></main>
    <script>go.onclick = () => {
        const text = editor.innerText.trim(); editor.textContent = '';
        const mine = document.createElement('div'); mine.setAttribute('role', 'article');
        mine.innerHTML = '<span>You</span><p></p>'; mine.querySelector('p').textContent = text; thread.append(mine);
        if (location.pathname === '/turns/new') history.replaceState(null, '', '/turns/c/42');
        setTimeout(() => {
            if (text.includes('signed out')) {
                // Like signed-out Grok: a box asking you to sign up, instead of an answer.
                const wall = document.createElement('div');
                wall.innerHTML = '<p>Continue your conversation</p><a href="/signup">Sign up for free</a>';
                thread.append(wall);
                return;
            }
            const theirs = document.createElement('div'); theirs.setAttribute('role', 'article');
            theirs.innerHTML = '<span>Bot</span><p></p>';
            theirs.querySelector('p').textContent = 'Answer of ' + text.length + ' characters.'; thread.append(theirs);
        }, 300);
    };</script>"""
# "list": like ChatGPT in Dec 2026, turns are <li> elements with generated class names, and nothing marks which is
# whose. Your message shows a "just now" caption at once; the answer takes 4 seconds to come.
LIST_PAGE = b"""<!doctype html><main><ul id="thread"></ul>
    <form id="compose"><textarea id="editor"></textarea><button type="submit" aria-label="Send prompt">Go</button></form></main>
    <script>if (location.pathname.includes('late')) {
        // Like a chat opened in a minimized window: the message box is drawn some seconds after the page loads.
        compose.hidden = true;
        setTimeout(() => { compose.hidden = false; }, 9000);
    }
    compose.onsubmit = e => {
        e.preventDefault();
        const text = editor.value; editor.value = '';
        const mine = document.createElement('li');
        mine.innerHTML = '<div class="x1a"><div class="x2b"></div><div class="x3c">just now</div></div>';
        mine.querySelector('.x2b').textContent = text; thread.append(mine);
        setTimeout(() => {
            const theirs = document.createElement('li'); theirs.innerHTML = '<div class="x4d"></div>';
            theirs.querySelector('.x4d').textContent = 'Answer of ' + text.length + ' characters.'; thread.append(theirs);
        }, 4000);
    };</script>"""
# "hop": like signed-in ChatGPT in Dec 2026, a new chat sets itself up after the message is in. Its address changes
# twice, the message shows twice and then not at all while the conversation reloads, and the sidebar says "Loading
# chats". Each turn is marked twice, on the turn and on the message inside it.
HOP_PAGE = b"""<!doctype html><nav><div role="status" id="side"></div></nav><main><div id="thread"></div>
    <form id="compose"><textarea id="editor"></textarea><button type="submit" aria-label="Send prompt">Go</button></form></main>
    <script>const turn = text => {
        const mine = document.createElement('article'); mine.dataset.messageRole = 'user';
        mine.innerHTML = '<div data-message-author-role="user"></div>'; mine.firstChild.textContent = text; thread.append(mine);
    };
    const answer = text => {
        const theirs = document.createElement('article'); theirs.innerHTML = '<div data-message-author-role="assistant"></div>';
        theirs.firstChild.textContent = 'Answer of ' + text.length + ' characters.'; thread.append(theirs);
    };
    compose.onsubmit = e => {
        e.preventDefault();
        const text = editor.value; editor.value = '';
        turn(text);
        if (location.pathname !== '/hop/new') { setTimeout(() => answer(text), 300); return; }
        history.pushState(null, '', '/hop/c/WEB-draft');
        setTimeout(() => turn(text), 300);
        setTimeout(() => { thread.replaceChildren(); side.textContent = 'Loading chats'; history.replaceState(null, '', '/hop/c/42'); }, 800);
        setTimeout(() => turn(text), 1800);
        setTimeout(() => answer(text), 2300);
    };</script>"""


class ChatPage(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        for prefix, page in (("/plain", PLAIN_PAGE), ("/turns", TURNS_PAGE), ("/list", LIST_PAGE), ("/hop", HOP_PAGE)):
            if self.path.startswith(prefix):
                self.wfile.write(page)
                return
        self.wfile.write(b"""<!doctype html><article class="answer">History</article>
            <form><textarea id="editor"></textarea><button type="button" id="post">Go</button></form>
            <script>// Like ChatGPT, a new chat may open with an unsent draft in its box: chatcode's, or the user's.
            if (location.pathname.startsWith('/leftover')) editor.value = '# CHATCODE RELAY BOOTSTRAP (v1)\\nWindows working directory: `D:/elsewhere`';
            if (location.pathname.startsWith('/mine')) editor.value = 'my own question';
            post.onclick = () => {
                const opened = location.pathname;
                const user = document.createElement('p'); user.className = 'my-message';
                user.textContent = editor.value; editor.value = ''; document.body.append(user);
                history.replaceState(null, '', '/thread/one');
                if (user.textContent.includes('signed out')) {
                    // Like signed-out ChatGPT: the message goes back into the box and no answer comes.
                    setTimeout(() => {
                        user.remove(); editor.value = user.textContent;
                        const alert = document.createElement('div'); alert.setAttribute('role', 'alert');
                        alert.textContent = 'Sign in to continue'; document.body.append(alert);
                    }, 500);
                    return;
                }
                const reply = document.createElement('article'); reply.className = 'answer';
                reply.textContent = 'Reply to ' + user.textContent;
                if (opened.startsWith('/relay-stuck')) {
                    const stop = document.createElement('button'); stop.setAttribute('aria-label', 'Stop');
                    document.body.append(stop);
                    reply.innerHTML = '<pre><code class="language-json"></code></pre>';
                    reply.querySelector('code').textContent = JSON.stringify({protocol:'chatcode-relay/v1',session:'test-session',tool_calls:[{tool:'fs_read',args:{path:'hello.txt'}}]});
                }
                if (opened.startsWith('/twice')) {
                    // Like ChatGPT in a minimized window: the message shows twice for a while, and the answer is slow.
                    document.body.append(user.cloneNode(true));
                    setTimeout(() => document.body.append(reply), 6000);
                    return;
                }
                if (opened.startsWith('/typed-after')) {
                    // The user types in the box while the answer is written.
                    setTimeout(() => { editor.value = 'my own question'; }, 300);
                    setTimeout(() => document.body.append(reply), 2500);
                    return;
                }
                if (opened.startsWith('/elsewhere')) {
                    // The tab moved on to another conversation of yours before the answer came.
                    setTimeout(() => { user.textContent = 'a question about something else'; }, 300);
                    return;
                }
                document.body.append(reply);
            };</script>""")

    def log_message(self, fmt, *args):
        pass


def _chromium() -> str:
    chromium = os.environ.get("WEB_AI_TEST_CHROMIUM") or shutil.which("chromium")
    if not chromium:
        cache = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
        chromium = next(cache.glob("chromium-*/chrome-win64/chrome.exe"), None)
    if not chromium:
        pytest.skip("Set WEB_AI_TEST_CHROMIUM to a Chromium build supporting unpacked extensions.")
    return str(chromium)


def _extension(tmp_path, first_port):
    extension = tmp_path / "extension"
    shutil.copytree(Path(__file__).resolve().parents[1] / "chrome-extension", extension)
    shared = extension / "src/shared.js"
    shared.write_text(shared.read_text(encoding="utf-8").replace("DEFAULT_PORT = 17337", f"DEFAULT_PORT = {first_port}"), encoding="utf-8")
    return extension


@contextmanager
def _browser_with_extension(tmp_path: Path, first_port: int):
    """A disposable Chromium profile whose extension looks for terminals from ``first_port``, and a chat page."""
    chromium = _chromium()
    extension = _extension(tmp_path, first_port)
    with ThreadingHTTPServer(("127.0.0.1", 0), ChatPage) as page:
        threading.Thread(target=page.serve_forever, daemon=True).start()
        browser = subprocess.Popen(
            [chromium, "--headless", "--no-first-run", "--disable-background-networking",
             f"--user-data-dir={tmp_path / 'profile'}", f"--disable-extensions-except={extension}",
             f"--load-extension={extension}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            yield f"http://127.0.0.1:{page.server_port}"
        finally:
            browser.terminate()
            browser.wait(timeout=10)
            page.shutdown()


def _wait_until(condition, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(.1)


def _chat_replies(bridge: BrowserBridge) -> list[dict]:
    return [{**event.data, "provider": "web"} for event in bridge.poll_events() if event.kind == "chat_reply"]


def test_chatgpt_adapter_confirms_sent_images_and_text_files(tmp_path):
    """Real bridge and extension, with the ChatGPT origin served entirely by a local test fixture."""
    chromium = _chromium()
    page_html = """<main></main><form><textarea id="prompt-textarea"></textarea>
      <button data-testid="send-button">Send</button></form><script>
      const form = document.querySelector('form'), editor = document.querySelector('textarea');
      editor.onpaste = event => {
        event.preventDefault();
        for (const file of event.clipboardData.files) {
          if (file.type === 'text/plain') {
            const chip = document.createElement('span');
            chip.dataset.testid = 'file-chip'; chip.textContent = file.name;
            chip.file = file;
            form.append(chip);
            continue;
          }
          const image = new Image(); image.alt = file.name; image.src = URL.createObjectURL(file);
          form.append(image);
        }
      };
      form.onsubmit = event => {
        event.preventDefault();
        const user = document.createElement('article');
        user.dataset.messageAuthorRole = 'user'; user.textContent = editor.value; editor.value = '';
        const widths = [];
        for (const image of Array.from(form.querySelectorAll('img'))) {
          widths.push(image.naturalWidth);
          if (editor.dataset.dropImage) image.remove();
          else user.append(image);
        }
        for (const chip of Array.from(form.querySelectorAll('[data-testid="file-chip"]'))) {
          if (editor.dataset.dropFile) chip.remove();
          else user.append(chip);
        }
        const answer = document.createElement('article'); answer.dataset.messageAuthorRole = 'assistant';
        answer.textContent = 'Image widths ' + widths.join(', ');
        document.querySelector('main').append(user, answer);
      };</script>"""
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), executable_path=chromium,
                headless=True, ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
            ctx.route("https://chatgpt.com/**", lambda route: route.fulfill(content_type="text/html", body=page_html))
            ap = ChatAutopilot(bridge, target=BUILT_IN["chatgpt"])
            _wait_until(lambda: ap.active, 15)
            assert ap.active
            files = (tmp_path / "one.jpg", tmp_path / "two.jpg")
            for path, width in zip(files, (21, 47)):
                Image.new("RGB", (width, 12), "blue").save(path)
            page = ctx.pages[0]
            page.goto("https://chatgpt.com/")
            assert page.locator("#prompt-textarea").is_visible()
            tab, = [t for t in bridge.request("tabs.list", {})["tabs"] if t["url"] == page.url]
            ap.link(tab, page.url)
            assert ap.send("Inspect both screenshots", images=files).submitted
            replies = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 12)
            (reply,) = replies
            assert ap.accepts_reply(reply) and reply["text"] == "Image widths 21, 47"
            ap.note_reply(reply)
            content = "start\r\n" + "é" * 14000 + "\nend"
            outcome = ToolCallOutcome(ToolCall("c1", "shell"), "ok", 1, content)
            relay = ExecutionContext(tmp_path, tmp_path / "caps", tmp_path / "logs")
            for previews in ((), files[:1]):
                text, log = prepare_tool_results([outcome], relay, attachment_budget=ap.text_attachment_budget(previews))
                assert log is not None
                assert ap.send(text, images=(*previews, log)).submitted
                chip = page.locator('[data-message-author-role=user] [data-testid=file-chip]').last
                assert chip.evaluate("el => el.file.text()") == content
                replies.clear()
                _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 12)
                reply, = replies
                ap.note_reply(reply)
            # Sent, but its turn does not show the files: the answer is watched for all the same, and chatcode is told.
            page.locator("#prompt-textarea").evaluate("el => el.dataset.dropFile = 'yes'")
            for message, attached in ((f"The filename {log.name} appears here too", (log,)), ("Drop these images", files)):
                receipt = ap.send(message, images=attached)
                assert receipt.submitted and receipt.attachments_unconfirmed and receipt.attached_by == "paste"
                replies.clear()
                _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 12)
                reply, = replies
                assert ap.accepts_reply(reply)
                ap.note_reply(reply)
                page.locator("#prompt-textarea").evaluate("el => el.dataset.dropImage = 'yes'")
            assert page.locator('[data-message-author-role=user]').count() == 5  # no second submission
            ctx.close()
    finally:
        bridge.stop()


def test_codex_local_chat_reads_only_the_submitted_turns_final_answer(tmp_path):
    """The /local/ transcript has separate user paragraphs, commentary and a final answer with no <pre>."""
    url = "https://chatgpt.com/local/test-conversation"
    prompt = "[USER TASK | chatcode-relay/v1]\ncwd: `C:/fixture` | session: test-session\n\ncan the app handle csv?"
    batch = '{"protocol":"chatcode-relay/v1","session":"test-session","tool_calls":[{"tool":"fs_read","args":{"path":"example.csv"}}]}'
    html = """<main></main><textarea aria-label="Unrelated editor">Keep this draft</textarea><div data-composer-footer-responsive>
      <div data-composer-input-layout><div data-codex-composer="true" role="textbox" contenteditable="true"></div></div>
      <button type="button" aria-label="Send" aria-disabled="true">Send</button></div><script>
      const editor = document.querySelector('[contenteditable]'), send = document.querySelector('button');
      window.submissions = 0;
      editor.oninput = () => setTimeout(() => send.setAttribute('aria-disabled', 'false'), 5000);
      send.onclick = () => {
        submissions++;
        const text = editor.innerText.trim(); editor.replaceChildren();
        const turn = document.createElement('section'); turn.dataset.contentSearchTurnKey = 'turn-' + submissions;
        turn.innerHTML = '<div data-local-conversation-user-anchor="true"><div data-user-message-bubble="true">' +
          '<div data-markdown-text-tone="user-message"></div></div></div>';
        const body = turn.querySelector('[data-markdown-text-tone]');
        const lines = text.split('\\n').filter(Boolean);
        for (const part of [lines.slice(0, -1).join('\\n'), lines.at(-1)]) {
          const p = document.createElement('p'), span = document.createElement('span');
          span.innerText = part; p.append(span); body.append(p);
        }
        document.querySelector('main').append(turn);
        const commentary = document.createElement('div');
        commentary.dataset.markdownTextStyle = 'assistant-message'; commentary.textContent = 'I will check.';
        turn.append(commentary);
        const other = document.createElement('section'); other.dataset.contentSearchTurnKey = 'another-turn';
        other.innerHTML = '<div data-local-conversation-final-assistant="true"><div data-markdown-text-style="assistant-message">Unrelated answer</div></div>';
        turn.after(other);
        setTimeout(() => {
          const answer = document.createElement('div'); answer.dataset.localConversationFinalAssistant = 'true';
          const message = document.createElement('div'); message.dataset.markdownTextStyle = 'assistant-message';
          if (text.startsWith('# CHATCODE')) message.textContent = 'What would you like to do?';
          else {
            message.innerHTML = 'JSON <code data-language="json"></code>';
            message.querySelector('code').textContent = window.batch;
          }
          answer.append(message, document.createElement('canvas')); turn.append(answer);
        }, 5200);
      };
      editor.onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); send.click(); } };
      </script>"""
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), executable_path=_chromium(),
                headless=True, ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
            ctx.route("https://chatgpt.com/**", lambda route: route.fulfill(content_type="text/html", body=html))
            page = ctx.pages[0]
            page.goto(url)
            page.evaluate("batch => window.batch = batch", batch)
            ap = ChatAutopilot(bridge, target=BUILT_IN["chatgpt"])
            _wait_until(lambda: ap.active, 15)
            tab, = [t for t in bridge.request("tabs.list", {})["tabs"] if t["url"] == url]
            ap.link(tab, url)
            assert ap.send(prompt).submitted
            params = {"tab_id": tab["id"], "text": prompt, "selectors": ap.target.selectors}
            with pytest.raises(BridgeError, match="no completed answer"):
                bridge.request("chat.retrieve", params)
            events = []
            _wait_until(lambda: events.extend(bridge.poll_events()) or any(e.kind == "chat_reply" for e in events), 15)
            reply, = [e.data for e in events if e.kind == "chat_reply"]
            assert reply["code_blocks"] == [{"lang": "json", "code": batch}], reply.get("text")
            assert all(e.data["text"] == reply["text"] for e in events if e.kind == "chat_progress" and e.data.get("text"))
            retrieved = bridge.request("chat.retrieve", params)
            assert any(e.data.get("visuals") for e in events if e.kind == "chat_progress")
            assert retrieved["visuals"] == reply["visuals"]
            page.locator('[data-content-search-turn-key="turn-1"] [data-local-conversation-final-assistant] '
                         '[data-markdown-text-style]').evaluate("el => el.remove()")
            image_only = bridge.request("chat.retrieve", params)
            assert image_only["visuals"] == reply["visuals"] and not image_only["code_blocks"]
            assert reply["visuals"][0].startswith("data:image/webp;base64,")
            assert retrieved["code_blocks"] == reply["code_blocks"]
            assert retrieved["text"] == reply["text"]
            with pytest.raises(BridgeError, match="does not exactly match"):
                bridge.request("chat.retrieve", {**params, "text": prompt.replace("csv?", "tsv?")})
            assert page.evaluate("submissions") == 1
            ap.note_reply({**reply, "provider": "web"})
            assert ap.send("# CHATCODE RELAY BOOTSTRAP (v1)\n\n```json\n" + batch + "\n```").submitted
            replies = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
            answer, = replies
            assert answer["text"] == "What would you like to do?" and answer["code_blocks"] == []
            assert page.evaluate("submissions") == 2 and page.locator("textarea").input_value() == "Keep this draft"
            ctx.close()
    finally:
        bridge.stop()


# ChatGPT signed in, as checked on chatgpt.com/c/... in Dec 2026: turns keyed by prompt id, three of them on the page at
# a time; a ProseMirror message box whose last button reads "Start Voice", "Send prompt" or "Stop"; your message drawn
# as markdown (inline code and code blocks, "Show more" on a long one), with a sent file as a card beside its bubble;
# the answer marked as the final response, after a thought summary that is marked as assistant text too.
KEYED_CHATGPT_PAGE = r"""<!doctype html><meta charset="utf-8">
    <style>#thread { height: 300px; overflow-y: auto } .clamped { max-height: 4lh; overflow: hidden }</style>
    <main><div id="thread"></div>
    <form><div data-composer-footer-responsive><div id="cards"></div>
      <div class="ProseMirror" contenteditable="true" role="textbox" aria-label="Ask ChatGPT"></div>
      <button type="button" aria-label="Dictate">Mic</button>
      <button type="button" id="action" aria-label="Start Voice">Voice</button></div></form></main>
    <script>
    window.submissions = 0;
    const thread = document.getElementById('thread');
    let editor = document.querySelector('.ProseMirror');
    const action = document.getElementById('action'), cards = document.getElementById('cards');
    const make = (tag, text, attrs = {}) => {
      const el = document.createElement(tag);
      if (text !== undefined) el.textContent = text;
      for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, value);
      return el;
    };
    const bubble = text => {
      // With window.cutAt set, a longer message shows only its opening on the page until "Show more" is pressed.
      if (window.cutAt && text.length > window.cutAt) text = text.slice(0, window.cutAt);
      const body = make('div', undefined, { style: 'white-space: pre-wrap' });
      text.split(/^```[^\n]*\n([\s\S]*?)\n```[ \t]*$/m).forEach((part, i) => {
        if (i % 2) {
          const pre = make('pre', undefined, { 'data-markdown-copy': 'code-block' });
          if (text.includes('End batch ')) pre.append(make('span', 'Text'));
          pre.append(make('code', part, { 'data-language': 'text' }));
          return body.append(pre);
        }
        part.split(/`([^`\n]+)`/).forEach((piece, j) => body.append(j % 2 ? make('code', piece) : piece));
      });
      const box = make('div', undefined, { 'data-user-message-bubble': 'true', 'data-user-message-has-prompt': 'true' });
      const long = text.length > 300, clamp = make('div', undefined, long ? { class: 'clamped' } : {});
      clamp.append(body);
      box.append(clamp);
      if (long) box.append(make('button', 'Show more', { type: 'button', 'data-markdown-copy': 'exclude' }));
      return box;
    };
    const answer = (el, key, words, code) => {
      const unit = make('div', undefined, { 'data-chatgpt-assistant-response': '', 'data-final-response': '',
        'data-content-search-unit-key': key + ':2:assistant' });
      unit.innerHTML = '<h4 data-conversation-role="assistant">ChatGPT said:</h4><div data-response-body>' +
        '<div data-markdown-text-style="assistant-message"><div data-markdown-copy="contents"></div></div></div>';
      const content = unit.querySelector('[data-markdown-copy]');
      if (words) content.append(make('p', words));
      if (code) {
        // window.undrawn: the answer is only its code block, not drawn yet, as in a window nobody looks at (live,
        // Dec 2026: it was on screen, and innerText had nothing of it).
        const block = make('div', undefined, { 'data-markdown-copy': 'code-block',
          ...(window.undrawn ? { style: 'content-visibility: hidden; contain-intrinsic-size: auto 80px' } : {}) });
        const scroller = make('div', undefined, { style: 'overflow-x: auto' }), pre = make('pre'), lines = make('code');
        lines.append(make('span', code.slice(0, 1)), make('span', code.slice(1)));
        pre.append(lines); scroller.append(pre);
        block.append(make('div', 'JSON', { contenteditable: 'false', 'data-markdown-copy': 'exclude' }), scroller);
        content.append(block);
      }
      el.querySelector('[data-talvt-turn-state]').append(unit);
    };
    const turn = (key, text, words) => {
      const el = make('div', undefined, { 'data-turn-key': key });
      el.innerHTML = '<div data-content-search-turn-key="' + key + '"><div data-talvt-turn-state="complete">' +
        '<h4 data-conversation-role="user">You said:</h4><div data-accepted-prompt-id="' + key + '">' +
        '<div class="cards"></div><div data-content-search-unit-key="' + key + ':0:user"></div></div></div></div>';
      el.querySelector('[data-content-search-unit-key]').append(bubble(text));
      if (words) answer(el, key, words);
      return el;
    };
    for (let i = 1; i <= 3; i++) thread.append(turn('earlier-' + i, 'Earlier question ' + i, 'Earlier answer ' + i));
    const ready = () => action.setAttribute('aria-label', editor.innerText.trim() ? 'Send prompt' : 'Start Voice');
    editor.addEventListener('input', ready);
    // Rebuild the editor after the bridge's initial draft check, preserving its contents.
    editor.addEventListener('input', () => setTimeout(() => {
      const replacement = editor.cloneNode(true);
      editor.replaceWith(replacement);
      editor = replacement;
      editor.addEventListener('input', ready);
    }, 50), {once: true});
    cards.parentElement.addEventListener('paste', event => {
      event.preventDefault();
      for (const file of event.clipboardData.files) {
        const card = make('span', undefined, { class: 'group/resource-card' });
        card.append(make('button', '', { type: 'button', 'aria-label': file.name }), make('span', file.name, { title: file.name }),
          make('button', 'x', { type: 'button', 'aria-label': 'Remove file' }));
        cards.append(card);
      }
    });
    action.onclick = () => {
      if (action.getAttribute('aria-label') !== 'Send prompt') return;
      const key = 'prompt-' + ++submissions, el = turn(key, editor.innerText.trim());
      editor.replaceChildren();
      for (const card of Array.from(cards.children)) {
        card.querySelector('[aria-label="Remove file"]').remove();
        el.querySelector('.cards').append(card);
      }
      const state = el.querySelector('[data-talvt-turn-state]');
      state.dataset.talvtTurnState = 'streaming';
      const thought = make('div', undefined, { 'data-chatgpt-assistant-response': '', 'data-content-search-unit-key': key + ':1:assistant' });
      thought.append(make('div', 'Planned the reply', { 'data-markdown-text-style': 'assistant-message', 'data-markdown-text-tone': 'secondary' }));
      state.append(thought);
      thread.append(el);
      const kept = thread.querySelectorAll('[data-turn-key]');
      if (kept.length > 3) kept[0].remove();
      action.setAttribute('aria-label', 'Stop');
      setTimeout(() => {
        answer(el, key, window.undrawn ? '' : 'Reading the file.', window.batch);
        state.dataset.talvtTurnState = 'complete';
        ready();
      }, 1500);
    };
    </script>"""


@pytest.mark.parametrize("extra", ["\u200b", "\ufeff", "X", " "])
def test_chatgpt_rechecks_reformatted_tool_result(extra):
    script = (Path(__file__).resolve().parents[1] / "chrome-extension/src/web-chat.js").read_text(encoding="utf-8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chromium(), headless=True)
        page = browser.new_page()
        page.route("https://chatgpt.com/c/**", lambda route: route.fulfill(content_type="text/html", body=KEYED_CHATGPT_PAGE))
        page.goto("https://chatgpt.com/c/test")
        page.evaluate(script.replace("export async function deliverToChat", "window.deliver = async function") + "; void 0")
        result = page.evaluate("""async ([extra, selectors]) => {
            Object.defineProperty(chrome, 'runtime', {value: {sendMessage: async () => ({})}});
            editor.addEventListener('input', () => queueMicrotask(() => {
                editor.innerText = editor.innerText.replace('abc', 'a' + extra + 'bc');
            }), {once: true});
            return window.deliver({url: location.href, text: '[WINDOWS TOOL RESULT | chatcode-relay/v1] abc',
                selectors, submit: true, site: 'ChatGPT', delivery_id: 'test'});
        }""", [extra, BUILT_IN["chatgpt"].selectors])
        count = page.evaluate("submissions")
        browser.close()
    if extra in ("\u200b", "\ufeff"):
        assert result.get("submitted") and count == 1, result
    else:
        assert count == 0 and "draft changed" in result["error"], result


def test_an_answer_chatgpt_has_not_drawn_yet_is_read_from_the_page(tmp_path):
    """Live, Dec 2026: the answer, a code block alone, was on screen in a background window, but not drawn; chatcode
    found no answer within 3 minutes, and looking for it later found none either."""
    url = "https://chatgpt.com/c/test-chat"
    prompt = "[WINDOWS TOOL RESULT | chatcode-relay/v1]\ncwd: `C:/fixture` | session: test-session\n\nThree previews."
    batch = '{"protocol":"chatcode-relay/v1","session":"test-session","tool_calls":[{"tool":"fs_read","args":{"path":"r.json"}}]}'
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), executable_path=_chromium(),
                headless=True, ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
            ctx.route("https://chatgpt.com/**", lambda route: route.fulfill(content_type="text/html", body=KEYED_CHATGPT_PAGE))
            page = ctx.pages[0]
            page.goto(url)
            page.evaluate("batch => { window.batch = batch; window.undrawn = true; }", batch)
            ap = ChatAutopilot(bridge, target=BUILT_IN["chatgpt"])
            _wait_until(lambda: ap.active, 15)
            tab, = [t for t in bridge.request("tabs.list", {})["tabs"] if t["url"] == url]
            ap.link(tab, url)
            assert ap.send(prompt).submitted
            replies = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 20)
            reply, = replies
            assert "error" not in reply, reply
            assert reply["code_blocks"] == [{"lang": "", "code": batch}] and batch in reply["text"]
            assert page.evaluate("[...document.querySelectorAll('[data-markdown-text-style=\"assistant-message\"]')].at(-1).innerText") == ""
            retrieved = bridge.request("chat.retrieve", {"tab_id": tab["id"], "text": prompt, "selectors": ap.target.selectors})
            assert retrieved["code_blocks"] == reply["code_blocks"]
            ctx.close()
    finally:
        bridge.stop()


def test_signed_in_chatgpt_chat_is_followed_by_turn_key_and_its_answer_can_be_retrieved(tmp_path):
    """The user turns stay three, so only their keys tell the new one; the page draws the message's markdown."""
    url = "https://chatgpt.com/c/test-chat"
    prompt = "[USER TASK | chatcode-relay/v1]\ncwd: `C:/fixture` | session: test-session\n\nok please do"
    batch = '{"protocol":"chatcode-relay/v1","session":"test-session","tool_calls":[{"tool":"fs_read","args":{"path":"a.gs"}}]}'
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), executable_path=_chromium(),
                headless=True, ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
            ctx.route("https://chatgpt.com/**", lambda route: route.fulfill(content_type="text/html", body=KEYED_CHATGPT_PAGE))
            page = ctx.pages[0]
            page.goto(url)
            page.evaluate("batch => window.batch = batch", batch)
            ap = ChatAutopilot(bridge, target=BUILT_IN["chatgpt"])
            _wait_until(lambda: ap.active, 15)
            tab, = [t for t in bridge.request("tabs.list", {})["tabs"] if t["url"] == url]
            ap.link(tab, url)
            # A tool result too long to show whole goes with its full output as a file, shown beside the bubble.
            relay = ExecutionContext(tmp_path, tmp_path / "caps", tmp_path / "logs")
            outcome = ToolCallOutcome(ToolCall("c1", "fs_read"), "ok", 1, "start\r\n" + "é" * 14000 + "\nend")
            tool_result, log = prepare_tool_results([outcome], relay, identify_result=True, attachment_budget=ap.text_attachment_budget(()))
            assert log is not None
            for text, files in ((prompt, ()), (tool_result, (log,))):
                assert ap.send(text, images=files).submitted
                replies = []
                _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 20)
                reply, = replies
                assert reply["code_blocks"] == [{"lang": "", "code": batch}], reply
                assert "Planned the reply" not in reply["text"]
                # The same answer as Markdown, for the chat view: the code block keeps the language its header names.
                assert reply["markdown"] == f"Reading the file.\n\n```json\n{batch}\n```"
                ap.note_reply(reply)
                params = {"tab_id": tab["id"], "text": text, "selectors": ap.target.selectors}
                retrieved = bridge.request("chat.retrieve", params)
                assert retrieved["code_blocks"] == reply["code_blocks"] and retrieved["text"] == reply["text"]
                assert retrieved["markdown"] == reply["markdown"]
            with pytest.raises(BridgeError, match="does not exactly match"):
                bridge.request("chat.retrieve", {**params, "text": prompt})
            # A message typed but never sent, as an older extension could leave one, is found in the
            # box: chatcode then sends it rather than looking for an answer that cannot come.
            unsent = prompt.replace("ok please do", "and the next step")
            page.evaluate("""text => {
              const box = document.querySelector('.ProseMirror');
              box.replaceChildren(...text.split('\\n').map(line => Object.assign(document.createElement('p'), { textContent: line })));
            }""", unsent)
            with pytest.raises(BridgeError, match="never sent") as caught:
                bridge.request("chat.retrieve", {**params, "text": unsent})
            assert caught.value.data.get("stage") == "in-box"
            # With words of the user's own beside it, it is not chatcode's message alone.
            page.evaluate("() => document.querySelector('.ProseMirror').append(Object.assign(document.createElement('p'), { textContent: 'mine' }))")
            with pytest.raises(BridgeError, match="does not exactly match"):
                bridge.request("chat.retrieve", {**params, "text": unsent})
            assert page.locator('[data-user-message-bubble]').last.locator('pre span').first.inner_text() == "Text"
            for altered in (tool_result.replace("Batch ", "Batch a", 1), tool_result[:-1]):
                with pytest.raises(BridgeError, match="does not exactly match"):
                    bridge.request("chat.retrieve", {**params, "text": altered})
            assert page.evaluate("submissions") == 2 and page.locator("[data-turn-key]").count() == 3
            ctx.close()
    finally:
        bridge.stop()


def test_a_long_message_chatgpt_shows_cut_short_is_still_known_as_sent(tmp_path):
    """ChatGPT (Dec 2026) puts only the opening of a long message on the page, with "Show more": before, chatcode took
    the turn for another message, reported the message as not sent although it was, and could not retrieve its answer."""
    url = "https://chatgpt.com/c/test-chat"
    batch = '{"protocol":"chatcode-relay/v1","session":"test-session","tool_calls":[{"tool":"fs_read","args":{"path":"a.gs"}}]}'
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), executable_path=_chromium(),
                headless=True, ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
            ctx.route("https://chatgpt.com/**", lambda route: route.fulfill(content_type="text/html", body=KEYED_CHATGPT_PAGE))
            page = ctx.pages[0]
            page.goto(url)
            page.evaluate("batch => { window.batch = batch; window.cutAt = 2500; }", batch)
            ap = ChatAutopilot(bridge, target=BUILT_IN["chatgpt"])
            _wait_until(lambda: ap.active, 15)
            tab, = [t for t in bridge.request("tabs.list", {})["tabs"] if t["url"] == url]
            ap.link(tab, url)
            relay = ExecutionContext(tmp_path, tmp_path / "caps", tmp_path / "logs")
            output = "\n".join(f"line {i}: " + "x" * 60 for i in range(90))
            tool_result, log = prepare_tool_results([ToolCallOutcome(ToolCall("c1", "win_powershell"), "ok", 1, output)], relay)
            assert log is None and len(tool_result) > 5000
            assert ap.send(tool_result).submitted
            assert page.locator("[data-user-message-bubble]").last.inner_text().count("line ") < 60  # shown in part
            replies = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 20)
            reply, = replies
            assert reply["code_blocks"] == [{"lang": "", "code": batch}], reply
            ap.note_reply(reply)
            params = {"tab_id": tab["id"], "text": tool_result, "selectors": ap.target.selectors}
            assert bridge.request("chat.retrieve", params)["code_blocks"] == reply["code_blocks"]
            # A message shown whole must match whole: one that is only the opening of it is another message.
            with pytest.raises(BridgeError, match="does not exactly match"):
                bridge.request("chat.retrieve", {**params, "text": tool_result[:1000]})
            assert page.evaluate("submissions") == 1
            ctx.close()
    finally:
        bridge.stop()


# ChatGPT's new message box, as on chatgpt.com/c/... signed in, in Dec 2026: a form[data-chatgpt-composer] with hidden
# file inputs ("Take a photo", "Attach photos", "Attach files") and a box of its own for what is attached
# ([data-composer-attachments]); each file shows there at once, busy while it uploads, and the send button waits for it.
# Like that page, "/c/no-paste" ignores a pasted file. "/c/no-files" takes no file at all.
NEW_COMPOSER_PAGE = r"""<!doctype html><meta charset="utf-8"><main id="thread">
    <div data-content-search-turn-key="earlier"><div data-accepted-prompt-id="earlier"><div data-user-message-bubble="true">
    Earlier question</div></div><div data-chatgpt-assistant-response><div data-markdown-text-style="assistant-message">
    Earlier answer</div></div></div></main>
    <form data-chatgpt-composer>
      <input type="file" accept="image/*" aria-label="Take a photo" capture="environment" hidden>
      <input type="file" accept="image/*" aria-label="Attach photos" multiple hidden>
      <input type="file" aria-label="Attach files" multiple hidden>
      <div data-composer-attachments></div>
      <div class="ProseMirror" contenteditable="true" role="textbox" aria-label="Ask ChatGPT"></div>
      <button type="button" id="send" aria-label="Send prompt" disabled>Send</button>
    </form>
    <script>
    window.submissions = 0;
    const box = document.querySelector('[data-composer-attachments]'), editor = document.querySelector('.ProseMirror');
    const send = document.getElementById('send'), mode = location.pathname;
    // late-upload: each file looks ready, then goes busy again while it goes to the site, with Send left on (live,
    // Dec 2026: chatcode found the pictures not ready as it was about to send, and left the message in the box).
    const late = mode === '/c/late-upload';
    const ready = () => { send.disabled = !editor.innerText.trim() || (!late && Boolean(box.querySelector('[aria-busy="true"]'))); };
    editor.addEventListener('input', ready);
    window.sentWhileBusy = false;
    window.attach = files => {
      for (const file of files) {
        // As live: the tile is a button named after the file, and its remove button shows only under the pointer.
        const tile = document.createElement('div'), view = document.createElement('button'), img = new Image();
        const remove = document.createElement('button');
        tile.setAttribute('aria-busy', 'true');
        view.type = 'button'; view.setAttribute('aria-label', file.name);
        img.alt = file.name; img.src = URL.createObjectURL(file); view.append(img);
        remove.type = 'button'; remove.setAttribute('aria-label', 'Remove ' + file.name); remove.style.visibility = 'hidden';
        remove.onclick = () => { tile.remove(); ready(); };
        tile.append(view, remove); box.append(tile);
        setTimeout(() => { tile.removeAttribute('aria-busy'); ready(); }, 800);
        if (late) {
          setTimeout(() => tile.setAttribute('aria-busy', 'true'), 1600);
          setTimeout(() => tile.removeAttribute('aria-busy'), 4500);
        }
      }
      ready();
    };
    // settling: uploads stay off for a moment, as after an answer; uploads-off: for good, as live (Dec 2026) after
    // dozens of pictures. The file inputs are disabled, with no stop button, and a pasted file is ignored.
    const inputs = document.querySelectorAll('input[type=file]');
    if (['/c/settling', '/c/uploads-off'].includes(mode)) inputs.forEach(input => { input.disabled = true; });
    if (mode === '/c/settling') setTimeout(() => inputs.forEach(input => { input.disabled = false; }), 3000);
    if (!['/c/no-paste', '/c/no-files'].includes(mode)) {
      editor.addEventListener('paste', e => {
        if (inputs[1].disabled) return;
        e.preventDefault(); attach(e.clipboardData.files);
      });
    }
    for (const input of document.querySelectorAll('input[type=file]')) {
      input.addEventListener('change', () => { if (mode !== '/c/no-files') attach(input.files); });
    }
    send.onclick = () => {
      if (box.querySelector('[aria-busy="true"]')) window.sentWhileBusy = true;
      const key = 'prompt-' + ++submissions, turn = document.createElement('div');
      turn.dataset.contentSearchTurnKey = key;
      turn.innerHTML = '<div data-accepted-prompt-id="' + key + '"><div data-user-message-bubble="true">' +
        '<div style="white-space: pre-wrap"></div></div></div>';
      turn.querySelector('[style]').textContent = editor.innerText.trim();
      for (const img of Array.from(box.querySelectorAll('img'))) turn.firstChild.append(img);
      box.replaceChildren(); editor.replaceChildren(); ready();
      document.getElementById('thread').append(turn);
      setTimeout(() => {
        const answer = document.createElement('div');
        answer.setAttribute('data-chatgpt-assistant-response', '');
        answer.innerHTML = '<div data-markdown-text-style="assistant-message"></div>';
        answer.firstChild.textContent = 'Saw ' + turn.querySelectorAll('img').length + ' pictures.';
        turn.append(answer);
      }, 300);
    };
    </script>"""


@pytest.mark.parametrize("mode,way", [("paste", "paste"), ("no-paste", "file input"), ("no-files", None),
                                      ("late-upload", "paste"), ("settling", "paste"), ("uploads-off", None)])
def test_pictures_go_another_way_or_the_message_is_taken_back_out_of_chatgpts_box(tmp_path, mode, way):
    """Live, Dec 2026: ChatGPT's new message box ignored pasted screenshots, and the tool result sat in it unsent."""
    url = f"https://chatgpt.com/c/{mode}"
    text = ("[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\ncwd: `C:/fixture` | session: test-session | time: 10:00:00 | "
            "calls: 2\n\nBoth previews are attached.")
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), executable_path=_chromium(),
                headless=True, ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
            ctx.route("https://chatgpt.com/**", lambda route: route.fulfill(content_type="text/html", body=NEW_COMPOSER_PAGE))
            page = ctx.pages[0]
            page.goto(url)
            ap = ChatAutopilot(bridge, target=BUILT_IN["chatgpt"])
            _wait_until(lambda: ap.active, 15)
            tab, = [t for t in bridge.request("tabs.list", {})["tabs"] if t["url"] == url]
            ap.link(tab, url)
            files = (tmp_path / "one.jpg", tmp_path / "two.jpg")
            for path, width in zip(files, (21, 47)):
                Image.new("RGB", (width, 12), "blue").save(path)
            if way:
                receipt = ap.send(text, images=files)
                assert receipt.submitted and receipt.attached_by == way and not receipt.attachments_unconfirmed
                replies = []
                _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
                reply, = replies
                assert reply["text"] == "Saw 2 pictures."  # each once: a way that worked is not followed by another
                assert page.evaluate("submissions") == 1 and not page.evaluate("sentWhileBusy")
                assert page.evaluate("[...document.querySelectorAll('input[type=file]')].every(el => !el.files.length)")
            else:
                with pytest.raises(BridgeError) as failure:
                    ap.send(text, images=files)
                assert failure.value.data.get("stage") == "attachments", failure.value
                if mode == "uploads-off":  # nothing is tried that cannot work
                    assert "ChatGPT has turned its file uploads off" in str(failure.value)
                else:
                    assert "it shows 0 of 2 (tried: paste, then file input, then drop)" in str(failure.value)
                assert "took its message back out of the message box" in str(failure.value)
                assert page.locator(".ProseMirror").inner_text().strip() == ""
                assert page.locator("[data-composer-attachments] *").count() == 0
                assert page.evaluate("submissions") == 0
                assert ap.recover_after is None  # nothing is in the chat: chatcode sends it again without the pictures
            ctx.close()
    finally:
        bridge.stop()


def test_chatcodes_own_unsent_message_and_pictures_in_chatgpts_box_make_way_for_the_next(tmp_path):
    """Live, Dec 2026: a tool result stayed in ChatGPT's box with its two pictures, and sending it again stopped at
    "already has an attachment". chatcode's own pictures (preview-<id>.jpg) go with its own unsent message; a picture
    of the user's stays, and nothing is typed over it."""
    url = "https://chatgpt.com/c/paste"
    text = "[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\ncwd: `C:/fixture` | session: test-session | calls: 2\n\nTwo previews."
    stale = text.replace("Two previews.", "Earlier previews.")
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), executable_path=_chromium(),
                headless=True, ignore_default_args=["--disable-extensions"],
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
            ctx.route("https://chatgpt.com/**", lambda route: route.fulfill(content_type="text/html", body=NEW_COMPOSER_PAGE))
            page = ctx.pages[0]
            page.goto(url)
            leave = """([text, names]) => {
              const editor = document.querySelector('.ProseMirror');
              editor.replaceChildren(...text.split('\\n').map(line => Object.assign(document.createElement('p'), { textContent: line })));
              attach(names.map(name => new File([new Uint8Array([255, 216])], name, { type: 'image/jpeg' })));
            }"""
            page.evaluate(leave, [stale, [f"preview-{'a' * 32}.jpg", f"preview-{'b' * 32}.jpg"]])
            ap = ChatAutopilot(bridge, target=BUILT_IN["chatgpt"])
            _wait_until(lambda: ap.active, 15)
            tab, = [t for t in bridge.request("tabs.list", {})["tabs"] if t["url"] == url]
            ap.link(tab, url)
            files = (tmp_path / "one.jpg", tmp_path / "two.jpg")
            for path, width in zip(files, (21, 47)):
                Image.new("RGB", (width, 12), "blue").save(path)
            receipt = ap.send(text, images=files)
            assert receipt.submitted and receipt.cleared_draft.startswith("[WINDOWS TOOL RESULT")
            replies = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
            assert replies[0]["text"] == "Saw 2 pictures."  # the new two, not the leftovers
            ap.note_reply(replies[0])

            page.evaluate(leave, ["", ["holiday.jpg"]])
            with pytest.raises(BridgeError, match="already has an attachment"):
                ap.send(text.replace("Two", "More"), images=files)
            assert page.locator("[data-composer-attachments] img").count() == 1 and page.evaluate("submissions") == 1
            ctx.close()
    finally:
        bridge.stop()


def test_extension_routes_two_turns_after_chat_url_changes(tmp_path):
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, provider="web", chat_url=url + "/start", selectors=SELECTORS)
            _wait_until(lambda: ap.available, 15)
            assert ap.active
            for new_chat, prompt in [(True, "first message"), (False, "tool result")]:
                ap.send(prompt, new_chat=new_chat)
                replies: list[dict] = []
                _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 12)
                (reply,) = replies
                assert ap.accepts_reply(reply)
                assert reply["text"] == "Reply to " + prompt and reply["chat_path"] == url + "/thread/one"
                ap.note_reply(reply)
    finally:
        bridge.stop()


def test_one_extension_serves_two_terminals_each_with_its_own_chat(tmp_path):
    # Two terminals, as two chatcode processes would start them: the second takes the next free port.
    first = BrowserBridge(port=0, chat_provider="web", folder="D:/first", session="first-0001")
    first.start()
    second = BrowserBridge(port=first.port, port_count=BRIDGE_PORT_COUNT, chat_provider="web",
                           folder="D:/second", session="second-0002")
    second.start()
    try:
        assert second.port != first.port
        with _browser_with_extension(tmp_path, first.port) as url:
            pilots = {
                bridge.session: (bridge, ChatAutopilot(bridge, provider="web", chat_url=f"{url}/{bridge.session}",
                                                       selectors=SELECTORS))
                for bridge in (first, second)
            }
            _wait_until(lambda: all(ap.available for _, ap in pilots.values()), 20)
            assert all(ap.active for _, ap in pilots.values())

            for name, (_, ap) in pilots.items():
                ap.send(f"task for {name}", new_chat=True)
            assert pilots["first-0001"][1].tab_id != pilots["second-0002"][1].tab_id

            received: dict[str, list[dict]] = {name: [] for name in pilots}
            _wait_until(lambda: [received[name].extend(_chat_replies(bridge)) for name, (bridge, _) in pilots.items()]
                        and all(received.values()), 12)
            time.sleep(1)  # nothing else arrives late
            for name, (bridge, ap) in pilots.items():
                received[name].extend(_chat_replies(bridge))
                (reply,) = received[name]
                assert reply["text"] == f"Reply to task for {name}" and ap.accepts_reply(reply)
    finally:
        second.stop()
        first.stop()


def test_a_terminal_switches_to_a_chat_site_while_connected(tmp_path):
    bridge = BrowserBridge(port=0)  # on Gemini, as a terminal starts when nothing else was picked
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, provider="gemini")
            _wait_until(lambda: ap.available, 15)
            # Picked in the web UI: the extension follows without reconnecting.
            ap.switch(custom_target(url + "/start", SELECTORS), enabled=True)
            bridge.set_chat_provider("web")
            assert ap.active and bridge.provider_synced
            first_tab = None
            for prompt in ("first chat", "second chat"):
                ap.send(prompt, new_chat=True)
                first_tab = first_tab or ap.tab_id
                assert ap.tab_id == first_tab  # a new chat reuses the window of the last one
                replies: list[dict] = []
                _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 12)
                (reply,) = replies
                assert ap.accepts_reply(reply) and reply["text"] == "Reply to " + prompt
                ap.note_reply(reply)
            # src/neon-page.js runs on the picked site, to keep its page going in a minimized window.
            found = bridge.request("dom.query", {"tab_id": ap.tab_id, "selector": "html[data-win-gemini-frames]"})
            assert found["total"] == 1
    finally:
        bridge.stop()


def test_a_chat_site_that_takes_the_message_back_is_reported(tmp_path):
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, target=custom_target(url + "/start", SELECTORS))
            _wait_until(lambda: ap.available, 15)
            ap.send("a message while signed out", new_chat=True)
            events: list = []
            _wait_until(lambda: events.extend(bridge.poll_events()) or "chat_reply" in [e.kind for e in events], 20)
            # The page looked again before it gave up, and says what it saw: on screen, so it did not scroll.
            recheck, = [{**e.data, "provider": "web"} for e in events if e.kind == "chat_recheck"]
            reply, = [{**e.data, "provider": "web"} for e in events if e.kind == "chat_reply"]
            assert ap.accepts_reply(recheck) and recheck["outcome"] == "paused" and not recheck["scrolled"]
            assert recheck["before"]["in_box"] and recheck["after"]["in_box"]
            assert not recheck["after"]["prompt"] and not recheck["after"]["reply"]
            assert ap.accepts_reply(reply) and "text" not in reply and reply["paused"] is True
            assert reply["error"] == ('127.0.0.1 took the message back without answering: it is in the message box '
                                      'again. 127.0.0.1 says: "Sign in to continue".')
    finally:
        bridge.stop()


# Like ChatGPT in a minimized window (Dec 2026): once sent, the message is drawn, then the conversation stops being
# drawn while nobody looks, until it is scrolled to its end. Then it shows the message again, with its answer
# ("redraw": "late" only when that scroll comes a second or more after the message went, "never" keeps it gone). The
# test sets whether the tab is on screen ("hidden"), and counts the messages sent and the scrolls made by setting
# the conversation's scrollTop (as the watch does when it looks again; following a turn scrolls it into view).
LOST_TURN_PAGE = """<!doctype html><meta charset="utf-8">
    <style>#thread { height: 120px; overflow-y: auto } .turn { min-height: 80px; white-space: pre-wrap }</style>
    <main><div id="thread"></div>
    <form id="composer"><textarea id="prompt-textarea"></textarea><button type="submit" data-testid="send-button">Send</button></form></main>
    <script>
    window.state = { hidden: true, redraw: 'on-scroll', sent: 0, scrolls: 0, goneAt: 0 };
    Object.defineProperty(document, 'hidden', { get: () => state.hidden });
    const thread = document.getElementById('thread'), editor = document.getElementById('prompt-textarea');
    for (let i = 0; i < 6; i++) {
        const old = document.createElement('div'); old.className = 'turn'; old.textContent = 'Earlier turn ' + i; thread.append(old);
    }
    const native = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTop');
    Object.defineProperty(thread, 'scrollTop', { get() { return native.get.call(this); },
        set(value) { state.scrolls++; native.set.call(this, value); } });
    document.getElementById('composer').onsubmit = event => {
        event.preventDefault();
        state.sent++;
        const text = editor.value; editor.value = '';
        const mine = document.createElement('article'); mine.className = 'turn';
        mine.innerHTML = '<div data-message-author-role="user"></div>'; mine.firstChild.textContent = text;
        thread.append(mine);
        setTimeout(() => { mine.remove(); state.goneAt = Date.now(); }, 300);
        thread.addEventListener('scroll', () => {
            const end = thread.scrollTop + thread.clientHeight >= thread.scrollHeight - 2;
            if (state.redraw === 'never' || !end || mine.isConnected) return;
            if (state.redraw === 'late' && Date.now() - state.goneAt < 1000) return;
            const theirs = document.createElement('article'); theirs.className = 'turn';
            theirs.innerHTML = '<div data-message-author-role="assistant"></div>';
            theirs.firstChild.textContent = 'Answer to ' + text;
            thread.append(mine, theirs);
        });
    };
    </script>"""


@pytest.mark.parametrize("hidden, redraw, scrolls, outcome", [
    # Following the newest turn keeps the conversation at its end, so the page draws it again at once: no need to look.
    (True, "on-scroll", 0, "answered"),
    (False, "on-scroll", 0, "answered"),
    (True, "late", 1, "resumed"),  # minimized: scrolled once on looking again, and the message and its answer come back
    (False, "late", 1, "resumed"),  # on screen too: the newest answer is kept in view
    (True, "never", 1, "paused"),  # still gone after one scroll
])
def test_a_message_gone_from_a_chatgpt_page_is_looked_for_again_before_anything_is_said(hidden, redraw, scrolls, outcome):
    """src/web-chat.js itself, on a stand-in chatgpt.com page, with chrome.runtime stubbed (no extension)."""
    script = (Path(__file__).resolve().parents[1] / "chrome-extension/src/web-chat.js").read_text(encoding="utf-8")
    text = "[WINDOWS TOOL RESULT | chatcode-relay/v1]\nshell ok: 3 files"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chromium(), headless=True)
        try:
            page = browser.new_page()
            page.route("https://chatgpt.com/__chatcode/web-chat.js",
                       lambda route: route.fulfill(content_type="text/javascript", body=script))
            page.route("https://chatgpt.com/c/**", lambda route: route.fulfill(content_type="text/html", body=LOST_TURN_PAGE))
            page.goto("https://chatgpt.com/c/42")
            page.evaluate("([hidden, redraw]) => { state.hidden = hidden; state.redraw = redraw; }", [hidden, redraw])
            page.evaluate("() => { document.getElementById('thread').scrollTop = 40; state.scrolls = 0; }")  # the user's place
            sent = page.evaluate("""async ([text, selectors]) => {
                window.messages = [];
                // The service worker: it keeps what the page tells it, and runs the clock of a hidden tab.
                Object.defineProperty(chrome, 'runtime', { configurable: true, value: { sendMessage: msg => {
                    messages.push(msg);
                    return new Promise(resolve => setTimeout(() => resolve({}), msg.type === 'wg:tick' ? msg.ms : 0));
                } } });
                const { deliverToChat } = await import('/__chatcode/web-chat.js');
                return deliverToChat({ url: location.href, text, selectors, submit: true, site: 'ChatGPT', delivery_id: 'd1' });
            }""", [text, BUILT_IN["chatgpt"].selectors])
            assert sent["submitted"] is True, sent
            page.wait_for_function("messages.some(m => m.type === 'wg:chat-reply')", timeout=20_000)
            messages = page.evaluate("messages")
            state = page.evaluate("state")
            in_view = page.evaluate("""() => {
                const thread = document.getElementById('thread'), answer = thread.querySelector('[data-message-author-role="assistant"]');
                const box = thread.getBoundingClientRect(), rect = answer?.getBoundingClientRect();
                return Boolean(rect) && rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1;
            }""")
        finally:
            browser.close()
    rechecks = [m for m in messages if m["type"] == "wg:chat-recheck"]
    reply, = [m for m in messages if m["type"] == "wg:chat-reply"]
    assert state["sent"] == 1 and state["scrolls"] == scrolls  # never sent again, and scrolled at most once
    if outcome == "answered":
        assert not rechecks
    else:
        recheck, = rechecks
        assert recheck["outcome"] == outcome and recheck["hidden"] is hidden and recheck["scrolled"] is True
        assert recheck["before"]["prompt"] is False and recheck["before"]["reply"] is False
        assert recheck["after"]["prompt"] is recheck["after"]["reply"] is (outcome == "resumed")
    if outcome == "paused":
        assert reply["paused"] is True and "text" not in reply
        assert reply["error"] == "ChatGPT no longer shows the message, even scrolled to the end of the conversation."
    else:
        assert reply["text"] == "Answer to " + text and "error" not in reply
        assert in_view  # the user's earlier place gave way to the answer


# A chatgpt.com stand-in whose answer takes as long as the test says: it shows a stop button until done() is called.
# Its clock (Date.now) runs as far ahead as the test moves window.skew.
LONG_ANSWER_PAGE = """<!doctype html><meta charset="utf-8">
    <main><div id="thread"></div>
    <form id="composer"><textarea id="prompt-textarea"></textarea><button type="submit" data-testid="send-button">Send</button></form></main>
    <script>
    const realNow = Date.now.bind(Date);
    window.skew = 0;
    Date.now = () => realNow() + window.skew;
    const thread = document.getElementById('thread'), editor = document.getElementById('prompt-textarea');
    let answer, stop;
    window.write = text => { answer.textContent = text; };
    window.done = text => { answer.textContent = text; stop.remove(); };
    document.getElementById('composer').onsubmit = event => {
        event.preventDefault();
        const mine = document.createElement('article');
        mine.innerHTML = '<div data-message-author-role="user"></div>';
        mine.firstChild.textContent = editor.value;
        editor.value = '';
        const theirs = document.createElement('article');
        theirs.innerHTML = '<div data-message-author-role="assistant"></div>';
        answer = theirs.firstChild;
        stop = document.createElement('button');
        stop.type = 'button';
        stop.dataset.testid = 'stop-button';
        stop.textContent = 'Stop';
        thread.append(mine, theirs);
        document.getElementById('composer').append(stop);
    };
    </script>"""


@pytest.mark.parametrize("finishes", [True, False])
def test_an_answer_still_being_written_after_ten_minutes_is_waited_for(finishes):
    """Live, Dec 15 2026: ChatGPT wrote whole files into its answers and took more than 10 minutes over one. The watch
    gave up at 10 minutes and chatcode took the message as dropped. It now waits while the page still works on the
    answer, for up to an hour, and says when it stopped watching an answer that may still come (timed_out)."""
    script = (Path(__file__).resolve().parents[1] / "chrome-extension/src/web-chat.js").read_text(encoding="utf-8")
    text = "[WINDOWS TOOL RESULT | chatcode-relay/v1]\nshell ok: 3 files"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chromium(), headless=True)
        try:
            page = browser.new_page()
            page.route("https://chatgpt.com/__chatcode/web-chat.js",
                       lambda route: route.fulfill(content_type="text/javascript", body=script))
            page.route("https://chatgpt.com/c/**", lambda route: route.fulfill(content_type="text/html", body=LONG_ANSWER_PAGE))
            page.goto("https://chatgpt.com/c/42")
            sent = page.evaluate("""async ([text, selectors]) => {
                window.messages = [];
                Object.defineProperty(chrome, 'runtime', { configurable: true, value: { sendMessage: msg => {
                    messages.push(msg);
                    return new Promise(resolve => setTimeout(() => resolve({}), msg.type === 'wg:tick' ? msg.ms : 0));
                } } });
                const { deliverToChat } = await import('/__chatcode/web-chat.js');
                return deliverToChat({ url: location.href, text, selectors, submit: true, site: 'ChatGPT', delivery_id: 'd1' });
            }""", [text, BUILT_IN["chatgpt"].selectors])
            assert sent["submitted"] is True, sent
            replies = lambda: [m for m in page.evaluate("messages") if m["type"] == "wg:chat-reply"]
            # Time passes as it does: a little at a time, with the page answering all along.
            for step in range(1, 8):
                page.evaluate("([step]) => { skew += 100_000; write('Writing the files, part ' + step); }", [step])
                page.wait_for_timeout(350)
            assert page.evaluate("skew") > 11 * 60_000 and not replies()  # past 10 minutes, still watched
            if finishes:
                page.evaluate("done('All seven files are written.')")
                page.wait_for_function("messages.some(m => m.type === 'wg:chat-reply')", timeout=10_000)
                reply, = replies()
                assert reply["text"] == "All seven files are written." and "error" not in reply
            else:
                while page.evaluate("skew") <= 60 * 60_000 and not replies():
                    page.evaluate("skew += 100_000")
                    page.wait_for_timeout(350)
                page.wait_for_function("messages.some(m => m.type === 'wg:chat-reply')", timeout=10_000)
                reply, = replies()
                assert reply["timed_out"] is True and "text" not in reply
                assert re.fullmatch(r"ChatGPT did not finish an answer within 6\d minutes\.", reply["error"]), reply
        finally:
            browser.close()


@pytest.mark.parametrize("path, expected", [("/plain/new", "Got {} characters."),
                                            ("/turns/new", "Bot\n\nAnswer of {} characters."),
                                            ("/list/new", "Answer of {} characters."),
                                            ("/hop/new", "Answer of {} characters.")])
def test_a_chat_site_with_no_selectors_is_worked_out_from_its_page(tmp_path, path, expected):
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, target=custom_target(url + path))
            _wait_until(lambda: ap.available, 15)
            for new_chat, prompt in [(True, "[USER TASK | relay] first message for a page without selectors"),
                                     (False, "[USER TASK | relay] and a follow-up in the same chat")]:
                ap.send(prompt, new_chat=new_chat)
                replies: list[dict] = []
                _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
                (reply,) = replies
                assert ap.accepts_reply(reply) and "error" not in reply, reply
                assert reply["text"].startswith(expected.format(len(prompt))), reply["text"]
                if path.startswith("/plain"):
                    assert reply["code_blocks"] == [{"lang": "json", "code": '{"ok": true}'}]
                    assert "mistakes" not in reply["text"]  # the footer was there before the message
                elif path.startswith("/turns"):
                    assert reply["chat_path"] == url + "/turns/c/42"
                elif path.startswith("/hop"):
                    assert reply["text"] == expected.format(len(prompt)) and reply["chat_path"] == url + "/hop/c/42"
                else:
                    assert reply["text"] == expected.format(len(prompt))  # not the "just now" under the message
                ap.note_reply(reply)
    finally:
        bridge.stop()


def test_a_slow_page_whose_saved_selectors_no_longer_fit_still_works(tmp_path):
    # A built-in site's selectors go stale when it changes its page: each is tried first, then the general rules.
    stale = {"composer": "#prompt-textarea", "send": "button[data-testid=send-button]",
             "reply": "[data-message-role=assistant]", "user": "[data-message-role=user]"}
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, target=custom_target(url + "/list/late", stale))
            _wait_until(lambda: ap.available, 15)
            prompt = "[USER TASK | relay] a message for a page drawn late"
            ap.send(prompt, new_chat=True)  # the message box shows 9 seconds after the page loads
            replies: list[dict] = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
            (reply,) = replies
            assert ap.accepts_reply(reply) and reply.get("text") == f"Answer of {len(prompt)} characters.", reply
    finally:
        bridge.stop()


def test_a_sign_up_box_instead_of_an_answer_is_reported(tmp_path):
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, target=custom_target(url + "/turns/new"))
            _wait_until(lambda: ap.available, 15)
            ap.send("[USER TASK | relay] a message while signed out", new_chat=True)
            replies: list[dict] = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
            (reply,) = replies
            assert ap.accepts_reply(reply) and "text" not in reply
            assert reply["error"] == ('127.0.0.1 asks you to sign in instead of answering ("Continue your conversation"): '
                                      'sign in to 127.0.0.1 in Chrome, then start a new chat.')
    finally:
        bridge.stop()


def test_an_answer_that_never_looks_finished_can_be_taken_as_it_stands(tmp_path):
    # The page keeps showing a stop button after its answer: the chat view shows the answer coming in, and
    # "Use the answer so far" takes it.
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, target=custom_target(url + "/plain/stuck"))
            _wait_until(lambda: ap.available, 15)
            prompt = "[USER TASK | relay] a message whose answer never looks finished"
            ap.send(prompt, new_chat=True)
            replies: list[dict] = []

            def answer_shown() -> bool:
                for event in bridge.poll_events():
                    data = {**event.data, "provider": "web"}
                    if event.kind == "chat_progress":
                        ap.note_progress(data)
                    elif event.kind == "chat_reply":
                        replies.append(data)
                report = ap.waiting()["report"]
                return bool(report and report["chars"])

            _wait_until(answer_shown, 10)
            report = ap.waiting()["report"]
            assert report["busy"] and report["text"].startswith(f"Got {len(prompt)} characters."), report
            time.sleep(4)  # long past the 3 seconds an answer needs to stand still
            answer_shown()
            assert not replies and ap.waiting()["silent"] < 3  # still waiting, and still hearing from the page

            ap.finish_now()
            _wait_until(lambda: answer_shown() and replies, 10)
            (reply,) = replies
            assert ap.accepts_reply(reply) and reply["text"].startswith(f"Got {len(prompt)} characters."), reply
            assert reply["code_blocks"] == [{"lang": "json", "code": '{"ok": true}'}]
            ap.note_reply(reply)
            with pytest.raises(BridgeError, match="not answering"):
                ap.finish_now()
    finally:
        bridge.stop()


def test_complete_relay_batch_survives_stuck_streaming_indicator(tmp_path):
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, provider="web", chat_url=url + "/relay-stuck", selectors=SELECTORS)
            _wait_until(lambda: ap.available, 15)
            ap.send("test relay batch", new_chat=True)
            replies = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 20)
            (reply,) = replies
            assert ap.accepts_reply(reply)
            assert 'test-session' in reply['code_blocks'][0]['code']
    finally:
        bridge.stop()


def test_a_message_chatcode_left_unsent_is_replaced_but_the_users_own_draft_is_kept(tmp_path):
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            # A new chat whose box still holds chatcode's startup prompt from an earlier run, for another folder.
            ap = ChatAutopilot(bridge, target=custom_target(url + "/leftover", SELECTORS))
            _wait_until(lambda: ap.available, 15)
            receipt = ap.send("first message", new_chat=True)
            assert receipt.cleared_draft == "# CHATCODE RELAY BOOTSTRAP (v1)\nWindows working directory: `D:/elsewhere`"
            replies: list[dict] = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 12)
            (reply,) = replies
            assert reply["text"] == "Reply to first message"

            # Text the user typed stays. Its tab is this terminal's chat all the same, for the user to look at.
            ap.switch(custom_target(url + "/mine", SELECTORS), enabled=True)
            with pytest.raises(BridgeError, match=r'already holds text that chatcode did not type \("my own question"\)') as caught:
                ap.send("second message", new_chat=True)
            assert ap.tab_id == caught.value.data["tab"]["id"] and ap.chat_path == url + "/mine"
            shown = bridge.request("chat.show", {"tab_id": ap.tab_id})
            assert shown["opened"] is False and shown["tab"]["id"] == ap.tab_id
    finally:
        bridge.stop()


def test_a_message_the_page_does_not_type_leaves_the_earlier_answer_awaited(tmp_path):
    """A message the chat page types none of (here the box holds the user's own words; as well, the chat still
    answers) used to end the extension's watch for the answer to the message before it: that answer never came."""
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, target=custom_target(url + "/typed-after", SELECTORS))
            _wait_until(lambda: ap.available, 15)
            ap.send("first message", new_chat=True)
            first = ap.pending_delivery
            time.sleep(1)  # the user has typed in the box
            with pytest.raises(BridgeError, match="already holds text that chatcode did not type") as caught:
                ap.send("second message")
            assert caught.value.data.get("stage") == "before-typing" and ap.pending_delivery == first
            replies: list[dict] = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 12)
            (reply,) = replies
            assert reply["delivery_id"] == first and reply["text"] == "Reply to first message"
            assert ap.accepts_reply(reply)
    finally:
        bridge.stop()


def test_a_message_shown_twice_is_still_this_conversation_and_a_left_one_says_why(tmp_path):
    bridge = BrowserBridge(port=0, chat_provider="web")
    bridge.start()
    try:
        with _browser_with_extension(tmp_path, bridge.port) as url:
            ap = ChatAutopilot(bridge, target=custom_target(url + "/twice", SELECTORS))
            _wait_until(lambda: ap.available, 15)
            ap.send("first message", new_chat=True)
            replies: list[dict] = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
            (reply,) = replies
            assert reply.get("text") == "Reply to first message", reply

            ap.switch(custom_target(url + "/elsewhere", SELECTORS), enabled=True)
            ap.send("second message", new_chat=True)
            replies = []
            _wait_until(lambda: replies.extend(_chat_replies(bridge)) or replies, 15)
            (reply,) = replies
            assert reply.get("error") == ("127.0.0.1 left the conversation before it answered: it shows another "
                                          'message of yours ("a question about something else").'), reply
    finally:
        bridge.stop()


# A rich answer as ChatGPT draws it (Dec 2026): semantic tags, plus data-d-component layout for cards. Made-up content.
RICH_ANSWER = r"""<div id="answer" data-markdown-text-style="assistant-message">
  <h2>1. What are these files?</h2>
  <p>They are <strong>exports</strong> from the <em>grading</em> tool: see <a href="https://example.com/docs">the docs</a>
     and <a href="javascript:alert(1)">this</a>.<span style="display: none">hidden</span><span class="sr-only">(opens)</span></p>
  <table><tbody>
    <tr><th>File</th><th data-d-align="end">Records</th><th>What to do</th></tr>
    <tr><td><code>a.csv</code></td><td data-d-align="end">12</td><td>Keep | merge</td></tr>
    <tr><td><code>b.csv</code></td><td data-d-align="end">3</td><td><p>Check</p><p>first</p></td></tr>
  </tbody></table>
  <div data-d-component="card">
    <div data-d-component="row"><span data-d-component="title">Pending grades</span><div data-d-component="spacer"></div>
      <span data-d-component="badge">36</span></div>
    <div data-d-component="box" data-d-has-width="true" style="width: 40%; height: 6px"></div>
    <div data-d-component="row"><span data-d-component="text">Unit 1</span><span data-d-component="text">20</span></div>
  </div>
  <ul><li>First <strong>point</strong><ul><li>nested</li></ul></li><li><p>Second</p></li></ul>
  <ol start="3"><li>three</li><li>four</li></ol>
  <blockquote><p>Quoted</p></blockquote>
  <p>Literal *stars* and [brackets]</p>
  <p>2. not a list</p>
  <p>Area <span class="katex"><span class="katex-mathml"><math><semantics><mrow></mrow>
     <annotation encoding="application/x-tex">\pi r^2</annotation></semantics></math></span>
     <span class="katex-html" aria-hidden="true">πr2</span></span> units</p>
  <div data-code-block="true" data-markdown-copy="code-block">
    <div data-markdown-copy="exclude" contenteditable="false"><svg aria-hidden="true"></svg><div>Python</div>
      <div data-code-block-controls="true"><button aria-label="Copy code"><svg></svg></button></div></div>
    <div><pre><code><span>print("a `tick`")</span>
<span>x = 1</span></code></pre></div>
  </div>
  <hr>
  <p>Done<button>Copy</button></p>
</div>"""

RICH_MARKDOWN = """## 1. What are these files?

They are **exports** from the *grading* tool: see [the docs](https://example.com/docs) and this.

| File | Records | What to do |
| --- | ---: | --- |
| `a.csv` | 12 | Keep \\| merge |
| `b.csv` | 3 | Check first |

Pending grades · 36

Unit 1 · 20

- First **point**
  - nested
- Second

3. three
4. four

> Quoted

Literal \\*stars\\* and \\[brackets\\]

2\\. not a list

Area $\\pi r^2$ units

```python
print("a `tick`")
x = 1
```

---

Done"""


def test_a_rich_answer_on_the_page_becomes_markdown():
    """src/markdown.js: headings, tables, cards, lists, math and code come out as Markdown; buttons and hidden text not."""
    script = Path(__file__).resolve().parents[1] / "chrome-extension/src/markdown.js"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chromium(), headless=True)
        try:
            page = browser.new_page()
            page.set_content(RICH_ANSWER)
            page.add_script_tag(path=str(script))
            markdown = page.evaluate("__chatcodeMarkdown(document.getElementById('answer'))")
            untouched = page.evaluate("document.getElementById('answer').outerHTML")
            empty = page.evaluate("[__chatcodeMarkdown(null), __chatcodeMarkdown(document.createElement('div'))]")
        finally:
            browser.close()
    assert markdown == RICH_MARKDOWN
    assert untouched == RICH_ANSWER  # the page is only read
    assert empty == ["", ""]


def test_popup_detects_excluded_port_and_resets(tmp_path):
    from win_gemini_cli.bridge import DEFAULT_EXTENSION_ID

    chromium = _chromium()
    bridge = BrowserBridge(port=0, folder="D:/test/demo", session="demo")
    bridge.start()
    try:
        extension = _extension(tmp_path, bridge.port)
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                str(tmp_path / "profile"), executable_path=chromium, headless=True,
                args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"],
            )
            try:
                page = context.new_page()
                page.set_default_timeout(10000)
                page.goto(f"chrome-extension://{DEFAULT_EXTENSION_ID}/src/popup.html")
                page.wait_for_selector(".terminal-port")
                page.locator("summary").click()
                page.fill("#port", str(bridge.port + 1))
                page.click("#port-form button[type=submit]")
                page.locator("#range-detail", has_text="detected").wait_for()
                page.click("#reset-port")
                page.wait_for_selector("#range-warning", state="hidden")
                page.wait_for_selector(".terminal-port")
                _wait_until(lambda: bridge.is_connected, 4)
                assert bridge.client_info["first_port"] == bridge.port
                original = bridge.client_info["browser_id"]
                other = pw.chromium.launch_persistent_context(
                    str(tmp_path / "other"), executable_path=chromium, headless=True,
                    args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"],
                )
                try:
                    popup = other.new_page()
                    popup.set_default_timeout(10000)
                    popup.goto(page.url)
                    popup.wait_for_selector(".take-over")
                    assert bridge.client_info["browser_id"] == original
                    assert not any(event.kind == "busy_rejected" for event in bridge.poll_events())
                    popup.click(".take-over")
                    page.wait_for_selector(".take-over")
                    _wait_until(lambda: bridge.preferred_browser != original, 4)
                    assert bridge.preferred_browser == bridge.client_info["browser_id"] != original
                finally:
                    other.close()
            finally:
                context.close()
    finally:
        bridge.stop()


def test_answer_images_charts_and_progress_cards():
    import base64
    import io
    script = Path(__file__).resolve().parents[1] / "chrome-extension/src/markdown.js"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chromium(), headless=True)
        page = browser.new_page()
        picture = io.BytesIO()
        Image.new("RGB", (160, 80), "red").save(picture, "PNG")
        page.context.add_cookies([{"name": "signed-in", "value": "yes", "url": "https://chatgpt.com"}])
        page.route("https://chatgpt.com/test", lambda route: route.fulfill(content_type="text/html", body="<main/>"))

        def photo(route):
            if "signed-in=yes" in (route.request.header_value("cookie") or ""):
                route.fulfill(content_type="image/png", body=picture.getvalue())
            else:
                route.fulfill(status=403)

        page.route("https://chatgpt.com/photo", photo)
        page.route("https://other.invalid/photo", lambda route: route.fulfill(content_type="image/png", body=picture.getvalue()))
        page.goto("https://chatgpt.com/test")
        page.set_content("""<canvas id="outside"></canvas><section>
          <canvas width="120" height="70"></canvas><img width="120" height="70">
          <svg width="200" height="80"><rect width="100%" height="100%" fill="blue"/></svg>
          <div data-d-component="card" style="width:300px">
            <div style="background:green;width:93%;height:12px" data-d-has-width="true"></div>
            <div>Approved 173</div>
          </div><svg width="16" height="16"></svg><canvas hidden></canvas>
          <img src="https://other.invalid/photo"><img src="/photo"></section>""")
        page.add_script_tag(path=str(script))
        original, images = page.evaluate("""async () => {
          const image = document.querySelector("img");
          image.src = outside.toDataURL();
          await image.decode();
          return [image.src, await __chatcodeCapture(__chatcodeVisuals([document.querySelector("section")]))];
        }""")
        browser.close()
    # The cross-origin image has no CORS permission. The signed-in same-origin one still arrives.
    assert len(images) == 5 and images[1] == original

    def pixels(src):
        return Image.open(io.BytesIO(base64.b64decode(src.split(",")[1]))).convert("RGB")
    assert pixels(images[2]).getpixel((50, 40))[2] > 230
    assert pixels(images[4]).getpixel((50, 40))[0] > 230
    bar = pixels(images[3])
    assert bar.getpixel((250, 5))[0] < 30 and bar.getpixel((295, 5))[0] > 230


def test_local_answer_viewer(tmp_path):
    import base64
    import io
    from win_gemini_cli.chat_log import ChatLog
    from win_gemini_cli.web_ui import WorkspaceServer

    picture = io.BytesIO()
    Image.new("RGB", (380, 110), "green").save(picture, "PNG")
    src = "data:image/png;base64," + base64.b64encode(picture.getvalue()).decode()
    log = ChatLog(lambda: {"waiting": {"draft": "Progress", "draft_html": "<strong>Progress</strong>",
                                       "visuals": [src], "text": "Writing"}})
    with WorkspaceServer(tmp_path, chat=log) as server, sync_playwright() as pw:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            browser = pw.chromium.launch(executable_path=_chromium(), headless=True)
            page = browser.new_page()
            page.set_default_timeout(6000)
            page.goto(server.url)
            page.click("#nav-chat")
            page.wait_for_selector(".chat-draft strong")
            page.click(".chat-draft .answer-visual")
            with page.expect_download() as save:
                page.click(".answer-viewer a")
            assert save.value.path().read_bytes() == picture.getvalue()
            page.keyboard.press("Escape")
            log.describe = lambda: {}
            log.add("assistant", "## Finished", markdown=True, visuals=[src])
            page.wait_for_selector(".msg.assistant h2")
            assert page.locator(".msg.assistant img").count() == 1
            browser.close()
        finally:
            server.shutdown()
            thread.join()
