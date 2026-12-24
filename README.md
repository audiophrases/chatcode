# chatcode

chatcode gives a web chat access to local Windows tools through a reviewed tool-call relay. Each relay session also opens a local web page with a chat view and, inside a Git checkout, source control.

## Choose a chat

Run `chatcode` in any folder (or run `chatcode --install-context-menu` once to add **Open with chatcode** to the Windows Explorer folder right-click menu) and it works with Gemini for you. It types the startup prompt, each tool result and your follow-up tasks into a Gemini chat in Chrome, and reads the replies back, so nothing needs copying. The chat runs in an existing linked Chrome tab or a new background tab beside the chatcode web UI, so the web UI stays in front. This needs the [Chrome extension](chrome-extension/README.md), loaded once per profile, and Chrome signed in to Gemini. If the extension is not connected yet, `chatcode` waits for it at startup; press any key to use the clipboard instead. Whenever a message cannot be typed in, it goes to the clipboard and the terminal says why.

To use another chat, pick it in the web UI: the globe menu in the chat view's header, next to **New chat**.

| Chat | What chatcode does |
| --- | --- |
| Gemini (the default) | Types into gemini.google.com. |
| ChatGPT | Types into chatgpt.com. Sign in to ChatGPT in Chrome first: signed out, it may take the message back and ask you to sign in. |
| Claude | Types into claude.ai. Sign in to Claude in Chrome first. |
| Grok | Types into grok.com. Sign in to Grok in Chrome first: signed out, it asks you to sign up instead of answering. |
| DeepSeek | Types into chat.deepseek.com. Sign in to DeepSeek in Chrome first. |
| Qwen | Types into chat.qwen.ai. Sign in to Qwen in Chrome first: signed out, it asks for your age before you can chat. |
| Other website… | Asks for the chat's address and types into the chat there: any chatbot, such as Mistral or Perplexity. |
| Clipboard | Copies each message for you to paste into any chat whose model can follow the tool-call format. Paste the startup prompt into the chat, copy its JSON tool calls, then paste each result back into the same conversation. |

Picking a chat starts a new relay chat there with the startup prompt. Messages you sent before the switch still go to the chat they were written for. Each site uses a Chrome tab rather than a separate browser window, and chatcode remembers the choice for its next run. Chat sites other than Gemini need version 0.7 of the Chrome extension, and 0.8 for the chat view to show how an answer is coming along; the chat view asks you to reload an older one.

The startup prompt is short. It says how to send a tool call, and lists the few tools a shell can't replace: editing files so you can review the change, screenshots and images, and pages open in Chrome. For everything else, the chat uses the PowerShell commands it already knows. ChatCode prefers PowerShell 7 or newer, including installations in standard Program Files directories that are missing from PATH, and falls back to Windows PowerShell 5.1. Bootstrap and reconnect messages report the detected shell version, executable, administrator status, Windows version and architecture. PowerShell tool results identify the selected version. Pass `shell: powershell` in tool arguments when legacy Windows PowerShell compatibility is needed. The prompt also lists the folder's top-level folders and files, so the chat knows where it is. In a Git checkout it adds the branch and the number of files in each folder, and leaves out the files Git ignores. Outside Git it leaves out hidden entries and folders such as `node_modules`. After 40 entries it gives only the number of the rest.

When Windows tool output overflows, Gemini and ChatGPT receive the complete UTF-8 `.txt` with the first result through the updated extension. A batch produces one file with every call’s output. The message shows each tool’s status and a few lines from the beginning and end. If the chat cannot accept the file or the attachments would exceed 5 MiB in total, the chat can use the saved path with `fs_read` or `fs_search`. If Gemini has not finished taking the file after 45 seconds, the extension takes the message and the file back out of the prompt box, and chatcode sends the result again once without the file, so the session does not stall with an unsent draft.

Sometimes Gemini answers with a generic error, such as “I encountered an error doing what you asked. Could you try again?”, or says it cannot reach your PC. For the error, chatcode sends “continue” for you, as a task like one you type. If Gemini says it cannot reach your PC, chatcode sends it a reminder of how the relay works. Either happens once: if Gemini answers that way again, chatcode sends nothing more, and the web UI says so and offers **Send again**. If Gemini then asks again for the tool calls that just ran, which it may do when the error cost it their results, they do not run twice: it gets their results again, once. Once Gemini runs tool calls again, a later error is handled the same way.

chatcode reads tool calls the way chatbots tend to write them:

- tool and argument names such as `shell`, `read_file`, `file_path` or `old_string`;
- OpenAI-style calls whose arguments are a JSON string;
- a single call, or a list of calls, without the wrapper;
- calls spread over several code blocks in one answer;
- JSON with comments, trailing commas, curly quotes or line breaks inside strings.

On sites other than Gemini:

- **Incoming answers** show formatted text as the reply grows. On the desktop and phone, select an answer image to enlarge it or download the copy held by ChatCode. The bridge can capture photos, canvas and SVG plots, and simple progress cards. Charts are static. Interactive embeds, protected cross-site images and some custom layouts may only appear in the linked chat. The bridge sends up to six visuals per answer, using smaller copies when necessary. Older pictures expire as the session fills up.
- **Images:** bridge 0.10 can attach screenshots to ChatGPT. It checks the previews before sending and checks the images in the posted turn. Other web chats use the clipboard for images.
- **Replies:** a reply counts as finished once its text has not changed for three seconds and the site no longer shows a stop button. In a window nobody looks at, ChatGPT may leave the newest answer undrawn; chatcode then reads its text from the page itself. While chatcode waits, the chat view says what it sees on the page: no answer yet, the answer so far and its length, or a stop button still showing. If the answer is there but chatcode keeps waiting, choose **Use the answer so far**. If the chat page has stopped reporting (it may have reloaded), that button uses the answer the page last reported, or tells you to copy it from the chat window. A long answer, such as whole files written out, can take more than 10 minutes: chatcode keeps watching while the page still works on it (its answer grows or it shows a stop button), for up to an hour. If the watch ends first, chatcode does not take the message as dropped: it copies nothing and looks for the answer below the message every 30 seconds for 20 minutes, as after a failed send. A message sent while the chat still answers, such as the same message again or **Remind AI about available tools**, fails without typing anything. It also fails when the message box holds text you typed yourself. Either way, chatcode keeps waiting for the answer in progress, or keeps looking for it.
- **Retry retrieving answer:** if an interruption prevents chatcode from reading a completed answer, use this button above the message box or in **Fix or restart…**. It appears when sending a message failed, or once the chat page has reported nothing for 10 seconds, not during a normal wait. It reads the answer already present in the linked conversation without submitting another prompt. It checks that the latest user message matches the outstanding relay message, refuses while the site is still answering, and ignores late replies from the original watch. ChatGPT shows only the opening of a long message (with **Show more**), so a long relay message matches by that opening. After a failed send, chatcode also does this on its own every 30 seconds for 20 minutes, with or without attachments: if the message reached the chat after all, or you sent it from the message box or pasted it from the clipboard, the answer comes back by itself and you do not need to copy it. Reload the updated Chrome extension and restart chatcode to enable this feature. If the message never left the chat's message box, chatcode finds it there and sends it, once, rather than waiting for an answer that cannot come; this button does the same. Recovery is limited to the outstanding message in the current relay session.
- **The newest answer stays in view:** while chatcode waits for an answer, it scrolls the chat so your message, and then the answer as it is written, stay visible above the message box, whether or not the window is on screen. This also keeps ChatGPT drawing the end of a long conversation, since it keeps only a few turns on the page at a time.
- **Answers keep their formatting:** an answer that asks for no tools shows in the chat view as the chat page drew it: headings, bold and italics, lists, tables, quotes, links and code blocks. The terminal shows the same formatting. A row of a card, such as ChatGPT's label-and-number rows, becomes one line. The chat view also keeps the explanation before a relay tool block. Buttons stay on the original site, and HTML written in the answer appears as plain text. Final answers are formatted too.
- **A message that disappears from the page:** this is weak evidence that the site refused it, because a ChatGPT window nobody is looking at may stop drawing the conversation. If your message has been missing for 3 seconds, chatcode looks again. In a ChatGPT tab, it scrolls the conversation to the end once and gives the page a few seconds to draw. It carries on only if the same conversation shows the whole message again with an answer below it. Otherwise chatcode pauses. It does not send the message again or copy it to the clipboard. The terminal and the chat view say what the page showed, for example that signed-out ChatGPT put the message back in its message box. Check the chat window. If the message and its answer are there, choose **Retry retrieving answer**. Choose **Send again** only if the chat doesn't have the message. Either way, the terminal prints a line about the check, and the session's audit log (the terminal prints its path at startup) records a `chat_recheck` entry. That entry says whether the message and an answer were on the page before and after the check.
- **Refused messages:** the terminal and the chat view say why, and the message is copied to the clipboard, when the site:
  - answers with a box asking you to sign in or sign up (signed-out Grok does this);
  - shows no answer that chatcode can find within 3 minutes;
  - or its tab is closed while it answers.
- **Pages chatcode doesn't know:** for **Other website…**, and for whatever a known site's settings leave out, chatcode works the page out as you would:
  - the message box is the one text box on the page;
  - the send button is the submit or "Send" button beside it, or else Enter sends;
  - your message is where the page shows its opening words;
  - the answer is the rendered markdown, or the conversation turn, that appears after your message.
- **When that guess is wrong:** the settings for ChatGPT, Claude and Grok match those pages as they were when checked, and a redesign can break them. Messages that cannot be typed in go to the clipboard, and the error names what was missing. **Other website…** takes optional CSS selectors for a page that needs them: the message box, the send button, each assistant reply, your own messages, and an indicator shown while the reply is streaming.

To try a chatbot that isn't in the menu, sign in to it in Chrome, choose **Other website…**, and give the address of its new-chat page. chatcode sends it the startup prompt; whether the model then follows the tool-call format is up to the model.

`chatcode --no-autopilot` starts with the clipboard relay even when a chat is picked. **G** in the terminal, or the chat view's **Fix or restart…** menu, turns the autopilot on or off at any time.

## Autonomous application testing

Start chatcode in the application folder. Give it a user flow and observable acceptance criteria.

```powershell
chatcode --test-loop --task "Fix the checkout. Verify two shoppers keep separate carts, run the functional tests, and inspect the order confirmation screenshot for overlapping text."
```

Choose **ChatGPT** or **Gemini** in the globe menu and sign in to that site in Chrome. The chat receives the test output and screenshot previews in the same turn. It can use the existing file-edit tools to fix a failure, replay the scenario, and compare the new evidence with the criteria.

| Tool | What the chat can verify |
| --- | --- |
| `test_app_start`, `test_app_status`, `test_app_stop` | Start a named PowerShell command, read recent output, and stop the app and its child processes. Each terminal owns its apps. Changing folders or exiting closes them. |
| `playwright_test` | Run an ordered scenario in headless Google Chrome. Steps can navigate, click, fill fields, press keys, assert visibility, text, values or CSS, and take screenshots. Each named user keeps separate cookies and storage for the duration of the call. |
| `shell` | Run the project's existing test suite and read its output and exit status. |
| `win_windows_list`, `win_ui` | Find a window, inspect accessible controls, invoke a button, fill a field or set a checkbox to an explicit state (`set_toggle`, `checked`). Controls must expose the corresponding Windows UI Automation pattern. |
| `win_input` | Native mouse and keyboard actions. Use `action` with `point: [x,y]` (fractions of the latest screenshot, from 0 to 1), `to` for dragging, `amount` for scrolling, `text` for typing or `keys` for shortcuts. Use `attach: true` to capture the result. |
| `win_screenshot`, `image_view` | Save the desktop or a visible window as a PNG. Set `attach` to `true` to send a preview with the result, or request a saved image later with `image_view`. |

A browser scenario call can look like this.

```json
{"tool":"playwright_test","args":{"url":"http://localhost:3000","steps":[
  {"user":"shopper","action":"click","selector":"#add-to-cart"},
  {"user":"shopper","action":"expect_text","selector":"#cart-count","text":"1"},
  {"user":"guest","action":"expect_text","selector":"#cart-count","text":"0"}
]}}
```

The browser test captures its final screen or the screen at a failed step. Add a `screenshot` step to inspect an intermediate state. All captures are saved locally. Up to three recent JPEGs travel with a scenario result, within the 5 MiB automatic message limit. Chrome runs with fresh test contexts. Use dedicated test accounts when the app needs sign-in.

During a testing task, a progress-only reply prompts the chat for its next checks. A `final_answer` ends the loop with evidence or a blocker. The relay keeps its selected approval mode and has no automatic turn limit by default. A missing screenshot, failed sign-in, or unavailable app is something the chat should report as unverified. ChatGPT's message box may ignore pasted screenshots, so chatcode also tries its file input and a drop. If none works, chatcode takes the message back out of the box and sends it without the pictures, with a note telling the chat it has not seen them, so the session does not stall with an unsent draft. When ChatGPT has turned its uploads off (its upload buttons stay disabled, as after many pictures in a short time), chatcode waits a few seconds, then sends the message without them in the same way. chatcode sends only once the pictures have shown as ready for a moment, and its own unsent message left in the box, with its own pictures, makes way for the next one. If ChatGPT shows the sent message but not its pictures, chatcode says so and still waits for the answer.

## Several terminals

You can run `chatcode` in several folders at once, each in its own terminal with its own chat.

- **One Chrome extension for all of them.** Each terminal listens on the first free port from 17337 to 17346, and the extension connects to every terminal it finds there. Its popup lists the terminals by folder. Each terminal types into its own chat tab and never into another terminal's.
- **Each terminal runs only its own tool calls.** Every terminal gets a session tag from its folder name, for example `my-repo-3f9a`. The startup prompt asks the chat to put it in every tool-call block. All terminals watch the same clipboard and receive every reply the extension reads, so each one runs only the calls tagged for it. An untagged reply runs only in the terminal whose chat tab it came from. With other terminals running, an untagged reply that you copy runs nowhere. Press **P** in the terminal that should run it.
- **A batch that just ran does not run twice by accident.** Sometimes a chat sends the same tool calls again right after they ran, with no message from you in between. It may not have seen the results, for example an attached file it could not read, or the page may have reported the same answer twice. If those calls change something, such as file edits, commits or most commands, the terminal holds them. The web UI then offers **Run them again** or **Send again**, which sends the chat the last results instead. Calls that only read run again as usual. So does a batch that failed in part, since the chat may be retrying it.
- **Copying doesn't disturb the browser relay.** The extension types each message into the chat page and reads the answer from the page. It never uses the Windows clipboard, so a Ctrl+C, yours or another terminal's, can't change what is typed or read. While the extension reads a terminal's chat, a tool-call block you copy runs only if it is new and tagged for that terminal, which is the copy you make when the page couldn't be read. A copy of an earlier answer, or relay JSON without a session tag, doesn't run. Press **P** to run it anyway.
- **When a message waits on the clipboard for you to paste,** because typing it into the chat failed, another terminal can copy its own message over it. The terminal then warns you. Paste the other terminal's message only into its own chat, and press **R** to copy this terminal's message again.
- **The banner and S list the other terminals,** with their tags and ports.

A terminal keeps its tag after **C** and after a restart in the same folder, so a chat that already uses the tag keeps working. A second terminal in the same folder gets a numbered tag, such as `my-repo-3f9a-2`.

### Colors and linked chats

Each terminal has a color: green, blue, purple, orange, cyan, pink or yellow. A folder keeps its color from run to run, and terminals running at the same time get different colors while there are enough. The color appears in:

- the terminal's banner;
- the web UI's left sidebar, the chatcode icon on its browser tab, and the strip above the chat;
- the extension popup's list of terminals;
- the terminal's chat tab in Chrome, which sits in a tab group of that color named `chatcode · <folder>` and has a thin stripe of the color at the top of the page;
- the extension's badge on that tab, which shows **ON** in the terminal's color. On a chat that no terminal uses, it shows a grey **LINK**: click it to link that chat to a terminal.

**Automatic extension updates** start with 0.10.4. If upgrading from an earlier version, click Reload on chatcode bridge in `chrome://extensions` once in each profile. Restarting Chrome is not enough: Chrome reads the version from the folder but keeps running the code it last loaded, so `chatcode` says when the extension that connected runs older code than its folder holds. Leave **Developer mode** on in every profile and update the shared folder as usual. Each running profile checks local files on worker startup and about every 30 seconds, even without a terminal. The bridge waits for active requests and watched replies before reloading and reconnecting. A closed profile checks when it starts. Chrome may still ask you to approve new permissions.

A green terminal's chat is green and a blue terminal's chat is blue. Red means something needs you, and grey means a chat no terminal uses.

**Carrying on after a restart.** chatcode remembers the last conversation of each folder: its site, address and title, in `last-chats.json` in chatcode's data folder. A new chat counts once it has an address of its own, usually after its first answer. When you start chatcode again in that folder, the chat view names that conversation and the strip above it has a **Carry on** button in the terminal's color. Select it before sending your first task, and the task goes to that conversation with the reconnect prompt described below. If the conversation is open in Chrome, its tab is linked to the terminal right away. If not, selecting **Carry on** reopens it in a tab beside chatcode. On startup, an available open tab showing the saved conversation is reused automatically; otherwise a new chat starts. Use **New chat** to explicitly start afresh. While another terminal is running in the same folder, chatcode doesn't offer the button, since that conversation is probably that terminal's chat. **Link a chat…** still lists it.

**Linking an open conversation.** A conversation from an earlier run, or one you started yourself, can become this terminal's chat:

- In the web UI, select **Link a chat…** in the strip above the chat. The list shows every chat open in Chrome, this terminal's first, each marked with the terminal it belongs to:

  | The list shows | Meaning |
  | --- | --- |
  | **This terminal's chat** | Linked here already. |
  | **Set up for this terminal before** | It uses this terminal's session tag, from an earlier run. |
  | **Set up for the terminal in X** or **for session X** (amber) | It uses another session's tag. Linking tells it this terminal's tag. |
  | **The terminal in X uses it** (that terminal's color) | **Move it here** takes it from that terminal, which then says so in red. |
  | **Not set up for chatcode yet** | Linking tells it how to reach this PC. |
  | **Your last chat in this folder** (badge) | The conversation chatcode remembers for this folder. When no tab shows it, it is listed as **Not open in Chrome**, and **Carry on here** opens it again with your next message. |

- In Chrome, open the conversation and click the chatcode bridge icon. **This chat** shows whose chat it is, with a **Link to** button for each terminal, named by its folder.

The linked tab takes the terminal's color right away. If the chat is on another site, chatcode switches to that site. Your next message starts with a short reconnect prompt, `[CHATCODE RECONNECT | chatcode-relay/v1]`, which gives the chat this terminal's folder, tools and session tag, and tells it that these replace anything earlier in the conversation.

**When something doesn't match**, nothing runs until you decide. A red notice in the chat says what happened, and the strip above the chat turns red:

| What happened | Buttons |
| --- | --- |
| This terminal's chat sent tool calls tagged for a session no running terminal has, for example a chat set up for another folder or an earlier run. | **Run them here** runs them, and from then on that tag counts as this terminal's. **Ask the chat to use this terminal's tag** sends `[SESSION CHANGE \| chatcode-relay/v1]`, and the chat sends the calls again with the right tag. |
| A Gemini chat that isn't linked to this terminal sent tool calls tagged for it. | **Link that chat and run them** |
| This terminal's chat was linked to another terminal. | **Link a chat…**; or start a new chat. |

Calls tagged for another terminal that is running are left to that terminal, without a notice.

### Several Chrome profiles

A terminal works with one Chrome profile at a time. ChatCode remembers the first profile to connect in each folder. Other profiles wait three seconds before trying an available terminal. **Connect here** changes the preference. An automatic fallback leaves it unchanged.

The popup flags custom port ranges and offers **Reset to 17337**. Run `chatcode --doctor` to see active terminals, listening ports, reported Chrome profile IDs, saved preferences and last chat tags. The report labels historical settings separately. Older sessions may have no profile information. Click the session tag in the web UI for connection details.

Gemini receives a shorter reminder by default after successful tool calls. If Gemini forgets how to use the relay, start a new session with `chatcode --no-compact-results` to restore full reminders. Errors and recovery messages keep full instructions. The latest task is kept in memory for reconnecting to the same conversation.

Keep **First port** set to `17337` (the default under **Connection** in the extension popup) in every Chrome profile so all profiles scan the same 10-port range (`17337`–`17346`). When they share that first port, any other profile with chatcode bridge still lists the terminal, with a dashed outline in the terminal's color, and the note "This terminal works with Chrome in another profile".

To use the chats of that profile instead:

1. In that profile, open the conversation you want, or a new chat on the site.
2. Click the extension's icon. Next to the terminal, select **Connect here**.
3. Under **This chat**, select **Link to** followed by the terminal's folder.

The tab takes the terminal's color, and your next message goes there, starting with the reconnect prompt. The terminal says that it changed profiles. Its old chat stays in the other profile, without a color. To switch back, select **Connect here** in the other profile. A profile never takes a terminal over by itself.

`--bridge-port N` gives a terminal a fixed port. For a port outside 17337–17346, set N as the first port in the extension popup under **Connection**. To split terminals between Chrome profiles for good, give each profile its own first port, and start each terminal with `--bridge-port` set to a port in that profile's range.

## ChatCode Remote for Android

Remote is included in normal ChatCode sessions. The hub works even when no project terminals are running. Keep the PC awake and signed in to Windows.

1. Install Tailscale on [Windows](https://tailscale.com/download/windows) and [Android](https://tailscale.com/docs/install/android), sign in with the same account, and enable MagicDNS and private HTTPS for [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve). Keep port 8443 dedicated to ChatCode. Leave Funnel off.
2. Run `chatcode --remote-startup enable` once on the PC, or use `install.bat --remote-startup`. Run this setup from an administrator terminal. It opens the tray app and registers a **ChatCode Remote** scheduled task for your Windows account, using highest privileges at sign-in without a repeated UAC prompt. Existing Startup shortcuts are migrated after successful registration. Remote sessions inherit the hub's privileges, so enable this only on a trusted PC and account. Windows UAC remains enabled for other applications. It retries while Tailscale connects. For a terminal-only hub, run `chatcode --remote --tailscale --remote-owner` instead. The hub listens on loopback port 17357. Serve supplies the HTTPS address and verifies the account on each request. **Every device signed in under the PC owner's Tailscale account with access to this service can use Remote.** No pairing code is needed. Trust only your own devices and local PC users.
3. Click the ChatCode Remote tray icon and choose **Show connection URL**. On Android, open the HTTPS address in Chrome and choose **Install**. Tap **Join** to continue a running session using its existing chat and approval mode. Tap **New session**, select a recent project or browse local drives, then press **Start** to open a separate terminal with the default Auto approval mode (no tool approval prompts, including high-risk calls), even if the same folder is already open. As with a local start, the terminal opens its web UI in the PC's default browser, which starts Chrome if it is closed. The bridge extension then connects, and your first task opens the chat tab. Chrome must be the default browser, with the extension enabled in the profile it opens.
4. In a session, tap **Controls** to pause or resume autopilot, reopen the PC's browser if Chrome was closed there (**Reopen browser on PC**, offered while the extension is disconnected), reopen or reload the desktop chat, retrieve or resend a message, finish an answer early, remind the AI about its tools, continue the last chat or start a new one. When the chat sent tool calls that the relay held back, the same menu runs them, runs repeated ones again, or asks the chat to use the session's tag, after you confirm. Only currently available actions appear. A request is queued until the relay can process it. The newest relay warning in the conversation also shows its suggested actions as buttons, until the chat moves on.
5. Tap **＋** beside the message to attach up to four images (10 MiB each), or paste a screenshot. Tap a thumbnail to remove it before sending. **Upload a file to the repository** separately copies a file (16 MiB maximum) to the Git root after confirmation. It never replaces an existing file or sends it to the model.
6. Tap **Git** to review working or staged diffs, stage and unstage changes, commit, inspect recent commits, or create and switch local branches. **Fetch** updates upstream counts, **Pull** only fast-forwards, and **Push** asks you to confirm the branch, commit and destination. Use **Refresh** after desktop changes. Git commands run on the PC with its credentials. Discard remains desktop-only.
7. Send text tasks, read replies, inspect tool calls, or approve once or deny when offered. High-risk approvals require the PC terminal. Tasks can run local tools within the relay's permissions. In Auto mode tools may run immediately. Check the conversation before resending after a timeout.

On Android Chrome with Tailscale owner access, tap **Enable alerts** on Sessions and allow notifications. A test alert confirms delivery. Tap **Alerts on** to turn them off for this device. The PC must stay awake with the hub running. The hub checks shared sessions every four seconds. It alerts for pending approvals (with the tool and the start of its arguments), final answers (with their first lines), relay warnings (with their text), a chat page that has stopped reporting for three minutes while an answer is awaited, and a session that has ended on the PC. Each alert's title names the PC and the session's folder. Tap an alert to open its session over Tailscale. A relay warning or a stalled page can also carry up to two buttons, such as **Retrieve answer**, **Resend last message**, **Reload chat on PC** or **Finish answer now**, which ask the PC for that action without opening the app. The PC checks that the session still offers it, and the answer replaces the alert. Held tool calls are run from the app only.

The relay also raises a warning when it stops on its own: when the chat site took the message back without answering, and when 20 minutes of looking for a missing answer found none.

Alerts use encrypted Web Push through Google’s push service. Payloads hold the alert's text, the session's folder name and a random session ID, encrypted for your phone: Google cannot read them, but receives delivery metadata such as timing. Android shows the text on the lock screen unless its notification settings hide sensitive content. The PC stores device subscriptions and a signing key in its ChatCode data folder. Alerts cover all shared sessions and persist across hub restarts. One-time pairing does not enable alerts.

Normal sessions add their folders to the recent project list on the PC. Authenticated Remote users can also browse directory names or enter an absolute local path and start in any accessible folder. Private sessions stay hidden, but their directories remain accessible. `chatcode --private` keeps a particular session out of Remote and does not add its folder. It does not remove a previously recorded project. The legacy `--share` flag remains accepted. Sessions without a workspace server (`--no-ui`) cannot be joined.

Use the tray menu to open the dashboard, inspect active sessions, restart the hub, toggle sign-in startup, or exit. The tray waits for a separately started hub to close before starting its own. Close the separate hub with Ctrl+C. Exiting the tray stops only the hub it started.

`chatcode --remote-startup status` checks the scheduled task and tray process. `disable` removes the sign-in task but leaves the current tray running; `remove` also exits the tray. Global installer updates reuse correctly configured scheduled tasks and report Remote refresh failures separately from package installation. Updates preserve the startup preference, and `install.bat --uninstall` removes the task. Use an administrator terminal for changes to elevated startup. The Explorer context-menu installer configures ChatCode to request administrator privileges; manual launches from Explorer can still display a UAC confirmation.

To use one-time pairing instead, omit `--remote-owner`. Enter the printed code within ten minutes and use **Unpair** while online to revoke it. Pairing expires in twelve hours or when the hub stops. For a local-only preview run `chatcode --remote` and open `http://127.0.0.1:17357` on the PC.

### Set up another PC

Each PC runs its own hub at its own address, `https://<pc-name>.<tailnet>.ts.net:8443`, so the phone gets one app per PC. Each app is named after its PC, as are its page and its alerts: **ChatCode Desktop** or **ChatCode Laptop** when Windows chose the computer name (DESKTOP-… or LAPTOP-…), otherwise **ChatCode** and the computer name. To change it, tap **Rename PC** on the Sessions screen before you choose **Install**. The home-screen label shows the PC's name alone, because launchers cut longer labels. An app that is already installed can keep its old name for a while; remove it and install it again to rename it at once.

To set up a PC, open PowerShell on it and run:

```powershell
irm https://raw.githubusercontent.com/audiophrases/chatcode/master/remotechatcodesetup.bat -OutFile "$env:TEMP\remotechatcodesetup.bat"; & "$env:TEMP\remotechatcodesetup.bat"
```

`remotechatcodesetup.bat` first checks that Windows trusts the sites it downloads from. Windows fetches a missing root certificate from Windows Update the first time a site needs it; where that is off, often by a privacy tool's `DisableRootAutoUpdate` policy, winget fails with *The certificate authority is invalid or incorrect* (0x80072f0d), and the script offers to add Windows Update's list of trusted root certificates, behind an administrator prompt. It installs Git, Google Chrome and Tailscale with winget when they are missing (if winget cannot get Tailscale, it opens Tailscale's download page in Chrome and waits), clones chatcode to `%USERPROFILE%\chatcode` (pass another folder as its argument), and signs in to Tailscale. Use the same Tailscale account as your phone: the hub serves only the account the PC is signed in to. MagicDNS and HTTPS certificates apply to the whole tailnet, so a PC added to a tailnet that already runs Remote needs no admin-console change. The script then runs `install.bat --remote-startup` and checks that the hub answers over Tailscale. Last, it opens `chrome://extensions` for the one manual step: load the extension unpacked from the `chrome-extension` folder, in each Chrome profile you use. Then open the address it prints on your phone and choose **Install**.

To update a PC later, run the same command again, run `remotechatcodesetup.bat` from its chatcode folder, or run `chatcode --update`. Each pulls from GitHub and reinstalls; the tray restarts with the new version.

## Web UI

Run `install.bat` once. Every `chatcode` session starts a local web UI right away and opens it in your browser. Type the first task in its chat or in the terminal: whichever is sent first starts the relay chat, and once you start typing in the terminal, messages from the page follow your terminal task. Its server listens only on this machine (127.0.0.1) and stops when the terminal session ends. Press **W** to open the page again. Use `--no-open` to print its address instead, `--ui-port` to choose the port, or `--no-ui` to leave it off.

In a Git checkout the page shows source control and chat. In any other folder it shows chat only. When **C** changes the working directory, the open page follows the new folder at the same address.

To review a repository without a relay session, open source control on its own:

```powershell
chatcode --ui
chatcode --ui --cwd D:/projects/my-repo
```

### Source control

Select a changed file to review its unified or split diff. The **+** and **−** controls stage or unstage that file, and **Stage all** and **Unstage all** move every change at once. The discard control restores an unstaged file to its staged or committed version, or deletes an untracked file, after you confirm. Enter a message and choose **Commit staged changes**. **Commit history** shows the last 30 commits and their patches.

Select the branch name, or press **B**, to switch to another local branch or create a new one from the current commit. Uncommitted changes come along unless Git would have to overwrite them.

Copy files into the repository with File Explorer, or drop them onto the workspace to add them to the repository root (up to 16 MiB per file, no overwrites). In **Working tree**, **Fetch** updates the remote branches without changing your files. **Pull** fetches and fast-forwards the current branch to its upstream. If both sides have new commits, it stops and leaves the merge or rebase to you. **Push** previews the remote branch before sending committed work. Ahead and behind counts use the upstream as of the last fetch.

### Chat

**Chat** shows the relay conversation: your tasks, the assistant's replies, and each batch of tool calls as it runs. A message sent there goes to the chat the same way as **T** in the terminal: typed in by the browser adapter, or copied to the clipboard for you to paste. You can send one while the chat is working, for example to ask how far along it is or to change what it does. No command is needed. While the chat is still answering chatcode's last message, or chatcode is still looking for that answer, your message is held, and the chat view marks it as held. It goes with the next tool result, in your words, as that result's `user_note`. If the chat finishes without asking for a tool, it goes on its own instead. Messages held together go as one. A message you send while tool calls run goes with their result. If you start a new chat or move to another chat before then, held messages are not sent anywhere: they were written for the chat you left, and the chat view says so. The phone app's messages and **T** in the terminal work the same way. **New chat** starts a fresh relay chat, like **B**, and uses any text in the box as its first task. The globe menu next to it picks the chat to type into (see [Choose a chat](#choose-a-chat)). `chatcode --ui` has no relay session, so its chat view only explains how to start one.

When the relay or the chat window gets stuck, use the **Fix or restart…** menu in the chat header. It lists only the options that apply at the time, in four groups:

| Option | Terminal key | What it does |
| --- | --- | --- |
| **The chat** | | |
| Show the chat window | | Brings the terminal's chat window to the front, restoring it if it is minimized. If the chat tab was closed, it finds the conversation in another tab or reopens it beside the chatcode web UI. Needs extension 0.9.1 or later. |
| Reload the chat page | | Loads the chat page again, for a page that stopped responding. If chatcode was waiting for an answer, the notice offers **Send again**. |
| Start over in a new chat | **B** | Opens a new chat and sends it the startup prompt. Same as **New chat** with an empty box. |
| Carry on with this folder's last chat | | While the terminal has no chat yet: makes the folder's last conversation its chat. |
| **Messages** | | |
| Remind AI about available tools | | Sends the full tool instructions in the current chat and asks the AI to continue where it left off. Use this if it says it cannot edit files. In clipboard mode, paste the reminder into the same chat. |
| Send the last message again | | Types the last message into the chat again. If it was the startup prompt, it starts a new chat. |
| Copy the last message to the clipboard | **R** | Copies it for you to paste into the chat yourself. |
| Run the tool calls on the clipboard | **P** | Runs the calls in an answer you copied from the chat. |
| **Held tool calls** | | |
| Run the held tool calls here / Ask the chat to use this terminal's session tag / Link the chat that sent them, and run them | | When a chat's tool calls were held back (see [Colors and linked chats](#colors-and-linked-chats)). |
| Run the repeated tool calls again | | When the chat sent the batch that just ran again, and it changes something (see [Several terminals](#several-terminals)). |
| **Browser autopilot** | | |
| Open this page in the PC's browser, to start Chrome | **W** | While the extension is disconnected, as when Chrome was closed: opens this page in the default browser, which starts Chrome. The extension then connects, and the next message, or **Show the chat window**, finds the chat again. Remote lists it as **Reopen browser on PC**. |
| Turn the browser autopilot on / off | **G** | Turning it on sends any message that was waiting for it. |

When a message cannot be typed in, or the chat drops it, the notice in the chat says why and has **Send again** and **Show the chat window** buttons. The chat tab still becomes this terminal's chat and takes its color, so you can find it, fix what the notice names, and send again into the same window. When the autopilot pauses after too many automatic turns in a row, the bar above the message box has **Turn the autopilot on**, which sends the waiting message.

**Unsent drafts.** Chat sites keep text you typed but did not send, even in a new chat. If chatcode finds one of its own messages there, such as the startup prompt from an earlier run in another folder, it replaces it and the chat view says so. Text you typed yourself is never replaced: the message waits, and the notice asks you to send or clear that text first.

### Approvals

A tool call that needs approval appears in the chat as a card with its diff or command, and in the terminal as before. Answer in either place; the first answer counts. While a call is waiting, **Chat** in the left sidebar shows **!** and the tab title starts with "Approval needed". **Always allow** stops asking about that tool for the rest of the session, except for commands. **Approve the rest** covers the remaining calls in the batch. High-risk calls, such as a recursive delete, can be denied on the page but only approved in the terminal.

The menu in the chat header sets the approval mode, as **A** does in the terminal. `--mode` sets it at startup, for example `chatcode --mode tiered` to review changes before they run.

| Mode | Runs without asking |
| --- | --- |
| Auto (`auto`, the default) | All tool calls, including high-risk calls |
| Guarded Auto (`auto-guarded`) | Every call without a safety warning |
| Ask for changes (`tiered`) | Read-only tools and commands |
| Ask every time (`ask-all`) | Nothing |
| Ask for changes, allow screenshots (`auto-safe`) | Read-only tools and commands, and screenshots |

Read-only commands are PowerShell commands that only look, such as `dir`, `Get-Content`, `Select-String`, `Get-Process`, and `git status`, `diff` or `log`. chatcode checks every part of a command, and any command it is not sure of asks, including anything with a script block, redirection or a call to a program it doesn't know. Commands for `cmd.exe` always ask.

Guarded Auto preserves the previous Auto approval behavior. Auto runs all tool calls without confirmation, including those classified as high risk. Risk detection remains active, and operating system permissions still apply. Other modes retain their existing approval policies. Use it with a chat you trust, in work you can restore, such as a Git checkout with everything committed. To opt into a pause after 30 consecutive automatic turns, use `--max-auto-turns 30`. Turn it back on in the chat view, or with **G** in the terminal.

For browser-assisted chat relay setup, see the [Chrome extension guide](chrome-extension/README.md).
