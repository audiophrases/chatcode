# chatcode

chatcode gives a web chat access to local Windows tools through a reviewed tool-call relay. Each relay session also opens a local web page with a chat view and, inside a Git checkout, source control.

## Choose a chat

Run `chatcode` and it works with Gemini for you. It types the startup prompt, each tool result and your follow-up tasks into a Gemini chat in Chrome, and reads the replies back, so nothing needs copying. The chat runs in a minimized Chrome window of its own, so the web UI stays in front. This needs the [Chrome extension](chrome-extension/README.md), loaded once and reloaded after each update, and Chrome signed in to Gemini. If the extension is not connected yet, `chatcode` waits for it at startup; press any key to use the clipboard instead. Whenever a message cannot be typed in, it goes to the clipboard and the terminal says why.

To automate another chat, give its address:

```powershell
chatcode --chat-url "http://localhost:3000/chat"
```

`--chat-url` opens the supplied URL in a new tab in the connected Chrome profile. Use the final signed-in address. This generic adapter sends text and watches for a new assistant reply in that conversation. Use **T** in the terminal for follow-ups. Unlike the Gemini adapter, it cannot send images: for those, follow the clipboard instructions and copy that turn’s reply back to the terminal.

`chatcode --no-autopilot` relays every message through the clipboard instead, which works with any web chat whose model can follow the tool-call format. Paste the startup prompt into the chat, copy its JSON tool calls, then paste each result back into the same conversation. **G** in the terminal turns the autopilot on or off at any time.

If a site uses custom controls, pass CSS selectors matching its editor, submit button and individual assistant messages, for example `--composer-selector "#prompt" --send-selector "#send" --reply-selector ".assistant-message"`. Use `--busy-selector` for a visible indicator while the reply is streaming. The adapter returns the reply once the text has settled for three seconds and the indicator is clear. For chats that assign a new URL after the first submission, `--user-selector` identifies the posted prompt. When controls or replies cannot be detected, copy the reply manually and continue through the clipboard.

## Several terminals

You can run `chatcode` in several folders at once, each in its own terminal with its own chat.

- **One Chrome extension for all of them.** Each terminal listens on the first free port from 17337 to 17346, and the extension connects to every terminal it finds there. Its popup lists the terminals by folder. Each terminal types into its own chat tab and never into another terminal's.
- **Each terminal runs only its own tool calls.** Every terminal gets a session tag from its folder name, for example `my-repo-3f9a`. The startup prompt asks the chat to put it in every tool-call block. All terminals watch the same clipboard and receive every reply the extension reads, so each one runs only the calls tagged for it. An untagged reply runs only in the terminal whose chat tab it came from. With other terminals running, an untagged reply that you copy runs nowhere. Press **P** in the terminal that should run it.
- **The banner and S list the other terminals,** with their tags and ports.

A terminal keeps its tag after **C** and after a restart in the same folder, so a chat that already uses the tag keeps working. A second terminal in the same folder gets a numbered tag, such as `my-repo-3f9a-2`.

`--bridge-port N` gives a terminal a fixed port. For a port outside 17337–17346, set N as the first port in the extension popup under **Connection**. To split terminals between Chrome profiles, give each profile its own first port, and start each terminal with `--bridge-port` set to a port in that profile's range.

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

Drop files onto the workspace or use **Upload files** to add them to the repository root, up to 16 MiB per file. Existing names are preserved. **Fetch** updates the remote branches without changing your files. **Pull** fetches and fast-forwards the current branch to its upstream. If both sides have new commits, it stops and leaves the merge or rebase to you. **Push** previews the remote branch before sending committed work. Ahead and behind counts use the upstream as of the last fetch.

### Chat

**Chat** shows the relay conversation: your tasks, the assistant's replies, and each batch of tool calls as it runs. A message sent there goes to the chat the same way as **T** in the terminal: typed in by the browser adapter, or copied to the clipboard for you to paste. **New chat** starts a fresh relay chat, like **B**, and uses any text in the box as its first task. `chatcode --ui` has no relay session, so its chat view only explains how to start one.

### Approvals

A tool call that needs approval appears in the chat as a card with its diff or command, and in the terminal as before. Answer in either place; the first answer counts. While a call is waiting, **Chat** in the sidebar shows **!** and the tab title starts with "Approval needed". **Always allow** stops asking about that tool for the rest of the session, except for commands. **Approve the rest** covers the remaining calls in the batch. High-risk calls, such as a recursive delete, can be denied on the page but only approved in the terminal.

The menu in the chat header sets the approval mode, as **A** does in the terminal. `--mode` sets it at startup, for example `chatcode --mode auto`.

| Mode | Runs without asking |
| --- | --- |
| Ask for changes (`tiered`, the default) | Read-only tools |
| Ask every time (`ask-all`) | Nothing |
| Ask for changes, allow screenshots (`auto-safe`) | Read-only tools and screenshots |
| Auto (`auto`) | Every call without a safety warning |

Calls with a safety warning ask in every mode. Warnings cover recursive or forced deletes, registry, permission and account changes, Windows system folders, permanent deletes, forced process kills, and pushes to `main` or `master`. Auto mode runs every other command and file change as soon as the chat sends it. Use it with a chat you trust, in work you can restore, such as a Git checkout with everything committed. The browser autopilot still pauses after `--max-auto-turns` automatic turns in a row.

For browser-assisted chat relay setup, see the [Chrome extension guide](chrome-extension/README.md).
