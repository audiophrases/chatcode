"use strict";

const $ = id => document.getElementById(id);
const svgNS = "http://www.w3.org/2000/svg";
const state = { repo: null, view: "tree", sourceView: "tree", selected: null, busy: false, pendingFiles: [], push: null, discard: null };
const chat = { available: null, rev: 0, entries: new Map(), nodes: new Map(), status: {}, seen: 0, sending: false, timer: 0, polling: false, waiting: 0, modeBusy: false, targetBusy: false };
const pageTitle = document.title;
let diffRequest = 0, refreshRequest = 0;
let diffLayout = "unified", currentPatch = "";

function node(tag, className = "", text = "") {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}

function icon(name) {
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(svgNS, "use");
  use.setAttribute("href", "/icons.svg#" + name);
  svg.append(use);
  return svg;
}

function notice(message = "", error = false) {
  $("notice").textContent = message;
  $("notice").hidden = !message;
  $("notice").classList.toggle("error", error);
}

async function request(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw Error(data.error || "Workspace request failed.");
  return data;
}

function post(path, data) {
  return request(path, {method: "POST",
    headers: {"Content-Type": "application/json", "X-Workspace-Request": "1"},
    body: JSON.stringify(data)});
}

const postAction = (action, data = {}) => post("/api/action", {action, ...data});

const statusNames = {M:"Modified", A:"Added", D:"Deleted", T:"Type changed", U:"Conflict", "?":"Untracked"};
const scopeNames = {working:"Working tree", staged:"Staged changes", history:"Commit"};
const same = (a, b) => a && b && a.scope === b.scope && a.path === b.path;

function entries() {
  const repo = state.repo;
  if (state.sourceView === "history") {
    return repo.history.map(c => ({scope:"history", path:c.id, title:c.subject, detail:c.short + " · " + c.author, commit:c}));
  }
  const result = [];
  for (const [scope, field] of [["working", "work"], ["staged", "index"]]) {
    for (const f of repo.files) {
      if (f[field] === ".") continue;
      const pieces = f.path.split("/");
      result.push({scope, path:f.path, title:pieces.pop(), detail:pieces.join("/"), status:f[field]});
    }
  }
  return result;
}

function controls() {
  const repo = state.repo, busy = state.busy;
  const conflicts = repo?.files.some(f => f.work === "U");
  $("commit").disabled = !repo || busy || conflicts || !repo.files.some(f => f.index !== ".") || !$("message").value.trim();
  $("commit").title = conflicts ? "Resolve conflicts and stage the resolved files first." : "Commit the staged files";
  $("message").readOnly = busy;
  $("push-open").disabled = !repo?.target || repo.head === "(initial)" || busy || (!!repo.upstream && repo.ahead === 0);
  $("push-open").title = repo?.target ? "Review push to " + repo.target.remote + "/" + repo.target.branch : "No push destination for this branch";
  $("pull").disabled = !repo?.upstream || busy;
  $("pull").title = repo?.upstream ? "Fetch and fast-forward from " + repo.upstream : "This branch has no upstream to pull from";
  $("fetch").disabled = !repo || busy;
  $("fetch").title = "Update remote branches without changing your files";
  $("branch-open").disabled = !repo || busy;
  $("branch-create").disabled = busy || !$("branch-name").value.trim();
  $("discard-submit").disabled = busy;
  $("refresh").disabled = busy;
  $("upload-open").disabled = !repo || busy;
  $("upload-submit").disabled = !state.pendingFiles.length || busy;
  $("picker").disabled = busy;
  $("push-submit").disabled = busy;
  for (const btn of document.querySelectorAll(".stage-btn, .group-action, #branch-list button")) btn.disabled = busy;
  $("chat-send").disabled = !chat.available || chat.sending || !$("chat-input").value.trim();
  $("chat-new").disabled = !chat.available || chat.sending;
  $("chat-input").disabled = !chat.available;
  $("chat-mode").disabled = !chat.available || chat.modeBusy;
  $("chat-target").disabled = !chat.available || chat.targetBusy;
  $("site-submit").disabled = chat.targetBusy;
}

function rowButton(name, title, className, onclick) {
  const button = node("button", "stage-btn " + className);
  button.append(icon(name));
  button.title = title;
  button.setAttribute("aria-label", title);
  button.disabled = state.busy;
  button.onclick = onclick;
  return button;
}

function renderRow(entry) {
  const row = node("div", "file-row");
  row.classList.toggle("selected", Boolean(same(entry, state.selected)));
  const item = node("button", "item");
  item.title = entry.scope === "history" ? entry.commit.subject : entry.path;
  item.setAttribute("aria-pressed", String(Boolean(same(entry, state.selected))));
  const label = node("span", "item-text");
  label.append(node("strong", "", entry.title));
  if (entry.detail) label.append(node("small", "", entry.detail));
  item.append(icon(entry.commit ? "commit" : "file"), label);
  if (!entry.commit) {
    const code = node("span", "status-code status-" + (entry.status === "?" ? "new" : entry.status), entry.status);
    code.title = statusNames[entry.status] || entry.status;
    item.append(code);
  }
  item.onclick = () => { state.selected = entry; renderList(); loadDiff(); };
  row.append(item);
  if (!entry.commit) {
    const stage = entry.scope === "working";
    if (stage && entry.status !== "U") {
      const untracked = entry.status === "?";
      row.append(rowButton("undo", (untracked ? "Delete " : "Discard changes to ") + entry.path, "discard-btn", () => openDiscard(entry)));
    }
    row.append(rowButton(stage ? "plus" : "minus", (stage ? "Stage " : "Unstage ") + entry.path, "",
      () => mutate(() => postAction(stage ? "stage" : "unstage", {path:entry.path}))));
  }
  return row;
}

function renderList() {
  const all = entries(), needle = $("filter").value.trim().toLowerCase();
  const matches = all.filter(e => (e.path + " " + e.title + " " + e.detail).toLowerCase().includes(needle));
  const conflicts = state.repo.files.some(f => f.work === "U");
  const content = document.createDocumentFragment();
  function group(label, rows, empty, action) {
    const heading = node("div", "group-name", label);
    heading.append(node("span", "count", String(rows.length)));
    if (action && !conflicts && all.some(e => e.scope === action.scope)) {
      const button = node("button", "group-action", action.label);
      button.title = action.title;
      button.disabled = state.busy;
      button.onclick = () => mutate(() => postAction(action.name));
      heading.append(button);
    }
    content.append(heading);
    if (rows.length) content.append(...rows.map(renderRow));
    else content.append(node("p", "empty-list", needle ? "No matches." : empty));
  }
  if (state.sourceView === "history") group("Recent commits", matches, "No commits yet.");
  else {
    group("Unstaged", matches.filter(e => e.scope === "working"), "No unstaged changes.",
      {scope:"working", name:"stage_all", label:"Stage all", title:"Stage every unstaged change, including new files"});
    group("Staged", matches.filter(e => e.scope === "staged"), "No staged files.",
      {scope:"staged", name:"unstage_all", label:"Unstage all", title:"Move every staged change back to the working tree"});
  }
  $("list").replaceChildren(content);
}

function render() {
  const r = state.repo, view = state.view, history = state.sourceView === "history";
  $("repo-name").textContent = r.name; $("repo-name").title = r.root;
  $("branch").textContent = r.branch; $("tracking").textContent = r.upstream ? "Tracking " + r.upstream : "No upstream";
  $("working-count").textContent = r.files.filter(f => f.work !== ".").length;
  $("staged-count").textContent = r.files.filter(f => f.index !== ".").length;
  $("ahead-count").textContent = r.upstream ? r.ahead + " / " + r.behind : "—";
  $("ahead-count").title = r.upstream ? "Compared with " + r.upstream + " as of the last fetch" : "No tracking branch";
  $("nav-count").textContent = r.files.length;
  $("page-title").textContent = view === "chat" ? "Chat" : history ? "Commit history" : "Source control";
  $("list-title").textContent = history ? "History" : "Changes";
  $("list-icon").replaceChildren(icon(history ? "history" : "layers"));
  $("commit-form").hidden = history;
  $("filter").placeholder = history ? "Filter commits…" : "Filter files…";
  document.body.classList.remove("no-git");
  showView();
  if (view === "chat") return;
  const all = entries();
  state.selected = all.find(e => same(e, state.selected)) || all.find(e => e.path === state.selected?.path) || all[0] || null;
  renderList(); controls(); loadDiff();
}

function showView() {
  const view = state.view;
  $("source-view").hidden = view === "chat";
  $("chat-view").hidden = view !== "chat";
  for (const [id, active] of [["nav-tree", view === "tree"], ["nav-history", view === "history"], ["nav-chat", view === "chat"]]) {
    $(id).classList.toggle("active", active);
    $(id).setAttribute("aria-current", active ? "page" : "false");
  }
  controls();
}

// Outside a Git repository the relay still runs, so the page offers its chat only.
function renderFolder() {
  const f = state.folder;
  document.body.classList.add("no-git");
  state.view = "chat";
  $("repo-name").textContent = f.name; $("repo-name").title = f.root;
  $("page-title").textContent = "Chat";
  $("tracking").textContent = f.error + " Source control is off.";
  showView();
}

function emptyDiff(title, description = "") {
  const view = node("div", "empty-diff");
  view.append(icon("diff"), node("strong", "", title));
  if (description) view.append(node("p", "", description));
  $("diff").replaceChildren(view);
}

function renderDiff(text) {
  currentPatch = text;
  const split = diffLayout === "split";
  const grid = node("div", split ? "diff-lines split" : "diff-lines");
  let old = 0, fresh = 0, hunk = false, additions = 0, deletions = 0;
  let removed = [], added = [];
  function sideCell(number, content, kind) {
    const cell = node("div", "side-cell " + kind);
    cell.append(node("span", "num", number), node("code", "", content));
    return cell;
  }
  function pair(left, right) {
    const row = node("div", "side-row");
    row.append(left || sideCell("", "", "gap"), right || sideCell("", "", "gap"));
    grid.append(row);
  }
  function flush() {
    for (let i = 0; i < Math.max(removed.length, added.length); i++) pair(removed[i], added[i]);
    removed = []; added = [];
  }
  for (const line of text.split("\n")) {
    const header = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (header) {
      flush();
      old = Number(header[1]); fresh = Number(header[2]); hunk = true;
      grid.append(node("div", "diff-line hunk", line)); continue;
    }
    if (line.startsWith("diff --git ")) hunk = false;
    const mark = line[0];
    if (!hunk || !["+", "-", " "].includes(mark)) {
      flush();
      if (!hunk && /^(index |--- |\+\+\+ )/.test(line)) continue;
      if (line.startsWith("diff --git ") && state.selected?.scope !== "history") continue;
      grid.append(node("div", "diff-line meta", line)); continue;
    }
    const add = mark === "+", del = mark === "-";
    if (add) additions++;
    if (del) deletions++;
    if (split) {
      const content = line.slice(1);
      if (del) removed.push(sideCell(String(old++), content, "del"));
      else if (add) added.push(sideCell(String(fresh++), content, "add"));
      else { flush(); pair(sideCell(String(old++), content, ""), sideCell(String(fresh++), content, "")); }
      continue;
    }
    const row = node("div", "diff-line" + (add ? " add" : del ? " del" : ""));
    row.append(node("span","num", add ? "" : String(old++)), node("span","num", del ? "" : String(fresh++)),
               node("span","mark", mark), node("code","",line.slice(1)));
    grid.append(row);
  }
  flush();
  $("diff").replaceChildren(grid);
  $("line-count").replaceChildren(node("span","add-count","+" + additions), node("span","del-count","−" + deletions));
}

async function loadDiff() {
  const token = ++diffRequest, selected = state.selected;
  currentPatch = "";
  $("line-count").replaceChildren(); $("preview-limit").textContent = "";
  $("diff-title").textContent = selected ? (selected.commit ? selected.commit.subject : selected.path) : "No selection";
  $("scope-label").textContent = selected ? scopeNames[selected.scope] : "No changes selected";
  if (!selected) {
    if (state.sourceView === "history") emptyDiff("No commits yet", "Stage a file and create the first commit.");
    else emptyDiff("Working tree is clean", "Open commit history to review earlier changes.");
    return;
  }
  $("diff").textContent = "Loading diff…";
  try {
    const data = await request("/api/diff?" + new URLSearchParams({scope:selected.scope, path:selected.path}));
    if (token !== diffRequest) return;
    if (data.text) renderDiff(data.text);
    else emptyDiff("No text changes", "This change may affect file metadata only.");
    $("preview-limit").textContent = data.truncated ? "Preview truncated" : "";
  } catch (e) { if (token === diffRequest) emptyDiff("Diff unavailable", e.message); }
}

async function refresh() {
  const token = ++refreshRequest;
  try {
    const result = await request("/api/state");
    if (token !== refreshRequest) return;
    if (result.git === false) { state.repo = null; state.folder = result; renderFolder(); }
    else { state.repo = result; state.folder = null; render(); }
  } catch (e) {
    if (token === refreshRequest) { notice(e.message, true); controls(); }
  }
}

async function mutate(fn, onSuccess) {
  if (state.busy) return;
  state.busy = true; controls(); notice();
  try {
    const result = await fn();
    if (onSuccess) onSuccess();
    notice(result.message);
  } catch (e) {
    if ($("dialog").open) { $("dialog-error").textContent = e.message; $("dialog-error").hidden = false; }
    else notice(e.message, true);
  } finally { await refresh(); state.busy = false; controls(); }
}

function switchView(view) {
  if (!state.repo || state.view === view) return;
  state.view = view;
  if (view !== "chat" && view !== state.sourceView) {
    state.sourceView = view; state.selected = null; $("filter").value = "";
  }
  render();
  if (view === "chat") { renderChat(true); pollChat(); $("chat-input").focus(); }
}
function showPanel(name) {
  for (const id of ["upload", "push", "help", "branch", "discard", "site"]) $(id + "-panel").hidden = id !== name;
  $("dialog-error").hidden = true;
  if (!$("dialog").open) $("dialog").showModal();
}
function updateUploadList() {
  $("upload-list").replaceChildren(...state.pendingFiles.map(f => node("li", "", f.name + " · " + Math.ceil(f.size / 1024) + " KiB")));
  controls();
}
function setUploads(files) { state.pendingFiles = Array.from(files); updateUploadList(); }
function openUpload(files = []) {
  $("picker").value = ""; setUploads(files); showPanel("upload");
}

function openBranches() {
  const r = state.repo;
  if (!r || state.busy) return;
  const buttons = r.branches.map(name => {
    const current = name === r.branch;
    const button = node("button");
    button.append(current ? icon("check") : node("span", "spacer"), node("span", "", name));
    button.setAttribute("aria-current", String(current));
    button.title = current ? "Current branch" : "Switch to " + name;
    button.onclick = () => { if (!current) mutate(() => postAction("switch", {branch:name}), () => $("dialog").close()); };
    return button;
  });
  $("branch-list").replaceChildren(...(buttons.length ? buttons : [node("p", "empty-list", "No branches have commits yet.")]));
  $("branch-name").value = "";
  showPanel("branch"); controls();
  $("branch-name").focus();
}

function openDiscard(entry) {
  const untracked = entry.status === "?";
  state.discard = {path:entry.path, status:entry.status};
  $("discard-title").textContent = untracked ? "Delete untracked file" : "Discard changes";
  $("discard-detail").textContent = untracked
    ? entry.path + " is not tracked by Git, so deleting it cannot be undone."
    : "Restore " + entry.path + " to its staged or last committed version? Your unstaged edits to it are lost.";
  $("discard-label").textContent = untracked ? "Delete file" : "Discard changes";
  showPanel("discard");
}

// ------------------------------------------------------------------ chat

const userStates = {queued:"Waiting for the terminal…", browser:"Sent to the chat", clipboard:"Copied. Paste it into your chat.", failed:"Not delivered. Copy it from the terminal."};
const resultStates = {browser:"Results sent to the chat", clipboard:"Results copied. Paste them into your chat.", failed:"Results not delivered. Copy them from the terminal."};

function clock(seconds) {
  return new Date(seconds * 1000).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"});
}

const decisionWords = {yes:"Approved", no:"Denied", always:"Always allowed", batch:"Approved with the rest of the batch"};
const answerLabels = {yes:"Approve", always:"Always allow", batch:"Approve the rest", no:"Deny"};
const callMarks = {pending:"·", running:"…"};

// Unified diffs get coloured lines; other previews (new file content, push targets) are shown as they are.
function previewBlock(text) {
  const pre = node("pre", "approval-preview");
  const diff = /^(--- |@@ )/m.test(text);
  for (const line of text.split("\n")) {
    const kind = !diff ? "" : line.startsWith("@@") ? "hunk" : /^(\+\+\+|---) /.test(line) ? "meta"
      : line[0] === "+" ? "add" : line[0] === "-" ? "del" : "";
    pre.append(node("span", kind, line || " "));
  }
  return pre;
}

function approvalEntry(e) {
  const waiting = e.state === "waiting";
  const wrap = node("div", "msg approval" + (waiting ? " waiting" : "") + (e.high_danger ? " danger" : ""));
  const body = node("div", "msg-body");
  const head = node("div", "approval-head");
  const risk = e.risk || "";
  head.append(icon("shield"), node("strong", "", waiting ? "Run " + e.tool + "?" : e.tool), node("span", "risk " + risk, risk.toUpperCase()));
  if (e.total > 1) head.append(node("span", "approval-count", "Call " + e.index + " of " + e.total));
  body.append(head);
  if (e.reasons?.length) {
    const list = node("ul", "approval-reasons");
    for (const reason of e.reasons) list.append(node("li", "", reason));
    body.append(list);
  }
  const args = node("pre", "approval-args", e.args);
  if (waiting) {
    // The diff or the command is what needs reviewing, so it is open; the raw arguments are one click away.
    if (e.preview) {
      body.append(previewBlock(e.preview));
      const more = node("details", "approval-details");
      more.append(node("summary", "", "Arguments"), args);
      body.append(more);
    } else body.append(args);
    const actions = node("div", "approval-actions");
    if (!e.web) actions.append(node("span", "approval-hint", "Answer in the terminal."));
    else {
      if (e.high_danger) actions.append(node("span", "approval-hint", "High-risk call: approve it in the terminal, or deny it here."));
      for (const option of ["yes", "always", "batch", "no"]) {
        if (!e.options.includes(option)) continue;
        const button = node("button", option === "yes" ? "primary" : option === "no" ? "deny" : "", answerLabels[option]);
        if (option === "always") button.title = "Run " + e.tool + " without asking for the rest of this session";
        if (option === "batch") button.title = "Approve this call and the rest of this batch, except high-risk calls";
        button.onclick = () => answerApproval(e.id, option, actions);
        actions.append(button);
      }
    }
    body.append(actions);
  } else {
    const more = node("details", "approval-details");
    more.append(node("summary", "", "Details"));
    if (e.preview) more.append(previewBlock(e.preview));
    more.append(args);
    body.append(more);
  }
  const answer = waiting ? (e.web ? "Waiting for your answer here or in the terminal" : "Waiting for your answer in the terminal")
    : (decisionWords[e.state] || e.state) + (e.by === "web" ? " in the web UI" : " in the terminal");
  wrap.append(body, node("div", "msg-meta", clock(e.time) + " · " + answer));
  return wrap;
}

function chatEntry(e) {
  const meta = [clock(e.time)];
  if (e.role === "approval") return approvalEntry(e);
  if (e.role === "notice" || (e.role === "user" && e.new_chat && !e.text)) {
    const text = e.role === "notice" ? e.text : "Started a new relay chat. " + (userStates[e.state] || "");
    const box = node("div", "msg notice", text);
    if (e.role === "notice" && e.actions?.length) {
      // A way out of what went wrong, while it is the latest news (renderChat hides it after).
      const actions = node("div", "notice-actions");
      for (const action of e.actions) {
        const button = node("button", "small-tool", noticeActions[action] || action);
        button.dataset.action = action;
        button.onclick = () => runAction(action);
        actions.append(button);
      }
      box.append(actions);
    }
    return box;
  }
  const wrap = node("div", "msg " + e.role);
  const body = node("div", "msg-body");
  if (e.role === "tool") {
    const calls = e.calls || [], running = e.state === "running";
    const head = node("div", "tool-head");
    head.append(icon("tool"), node("span", "", running ? "Running tools…" : "Ran " + calls.length + (calls.length === 1 ? " tool" : " tools")));
    body.append(head);
    if (e.text) body.append(node("p", "tool-thought", e.text));
    const list = node("ul", "tool-calls");
    for (const call of calls) {
      const status = call.status || "running";
      const item = node("li");
      item.title = call.tool + " " + call.args;
      item.append(node("span", "tool-status " + status, callMarks[status] || status.toUpperCase()),
                  node("strong", "", call.tool), node("span", "args", call.args));
      if (call.ms !== undefined) item.append(node("span", "tool-time", call.ms + " ms"));
      list.append(item);
    }
    body.append(list);
    if (e.delivery) meta.push(resultStates[e.delivery] || "");
  } else {
    body.textContent = e.text;
    if (e.role === "user") {
      if (e.new_chat) meta.push("New chat");
      meta.push(userStates[e.state] || "");
      wrap.classList.toggle("failed", e.state === "failed");
    } else {
      meta.unshift(e.final ? "Final answer" : "Assistant");
      wrap.classList.toggle("final", Boolean(e.final));
    }
  }
  if (e.truncated) meta.push("Shortened here. The terminal has the full text.");
  wrap.append(body, node("div", "msg-meta", meta.filter(Boolean).join(" · ")));
  return wrap;
}

function chatPlaceholder() {
  const box = node("div", "chat-empty");
  if (chat.available === false) {
    box.append(icon("chat"), node("strong", "", "Chat needs a relay session"),
      node("p", "", "Run chatcode without --ui, then press W in the terminal to open this page with chat."));
  } else {
    box.append(icon("chat"), node("strong", "", "Ask the assistant for something"),
      node("p", "", "Messages go to your relay chat like the T command. Tool calls that need approval appear here, and you can answer them here or in the terminal."));
  }
  return box;
}

function renderChat(changed = []) {
  const log = $("chat-log");
  const nearBottom = changed === true || log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  for (const e of Array.isArray(changed) ? changed : []) {
    const element = chatEntry(e), previous = chat.nodes.get(e.id);
    if (previous) previous.replaceWith(element); else log.append(element);
    chat.nodes.set(e.id, element);
  }
  while (chat.nodes.size > 300) {
    const [id, element] = chat.nodes.entries().next().value;
    element.remove(); chat.nodes.delete(id); chat.entries.delete(id);
  }
  const placeholder = log.querySelector(".chat-empty");
  if (!chat.nodes.size && !placeholder) log.replaceChildren(chatPlaceholder());
  else if (chat.nodes.size && placeholder) placeholder.remove();
  else if (placeholder && changed === true) placeholder.replaceWith(chatPlaceholder());
  if (nearBottom) log.scrollTop = log.scrollHeight;

  const status = chat.status || {};
  $("chat-delivery").textContent = status.label || "";
  $("chat-delivery").title = status.label || "";
  $("chat-delivery").className = "chat-delivery " + (status.delivery || "");
  $("chat-delivery").hidden = !chat.available || !status.label;
  // While the chat site's answer is awaited: what its page shows so far, and a way to stop waiting. Or, with the
  // browser autopilot off, a way to turn it back on.
  const waiting = chat.available && status.waiting;
  const paused = chat.available && !waiting && status.paused;
  $("chat-waiting").hidden = !waiting && !paused;
  $("chat-waiting-text").textContent = waiting ? waiting.text : paused ? "The browser autopilot is off: messages are copied to the clipboard for you to paste." : "";
  $("chat-waiting").querySelector(".waiting-dot").classList.toggle("paused", Boolean(paused));
  $("chat-finish").hidden = !waiting || !waiting.can_finish;
  $("chat-resume").hidden = !paused;
  $("chat-resume").disabled = Boolean(chat.acting);
  renderRecover(status);
  const offered = new Set((status.actions || []).map(([action]) => action));
  for (const actions of log.querySelectorAll(".notice-actions")) {
    actions.hidden = actions.parentElement !== log.lastElementChild;
    for (const button of actions.children) {
      button.hidden = !offered.has(button.dataset.action);
      button.disabled = Boolean(chat.acting);
    }
  }
  if (!waiting) chat.finishing = false;
  $("chat-finish").disabled = Boolean(chat.finishing);
  const last = Math.max(0, ...chat.entries.keys());
  if (state.view === "chat" && !document.hidden) chat.seen = Math.max(chat.seen, last);
  const all = [...chat.entries.values()];
  const unread = all.filter(e => e.id > chat.seen && e.role === "assistant").length;
  chat.waiting = all.filter(e => e.role === "approval" && e.state === "waiting").length;
  const badge = $("chat-unread");
  badge.textContent = chat.waiting ? "!" : String(unread);
  badge.title = chat.waiting ? "A tool call is waiting for your approval" : unread + (unread === 1 ? " new reply" : " new replies");
  badge.classList.toggle("attention", chat.waiting > 0);
  badge.hidden = !chat.waiting && !unread;
  document.title = (chat.waiting ? "Approval needed · " : "") + pageTitle;
  renderMode(status);
  renderTarget(status);
  controls();
}

// The chat picker: the chat messages go to, or the one the terminal is about to switch to.
function renderTarget(status) {
  const pick = $("chat-target-pick"), select = $("chat-target"), targets = status.targets || [];
  const current = status.target_pending || status.target;
  // A website picked before keeps its own entry; "Other website…" picks a new one.
  const custom = status.target === "custom" && !status.target_pending ? [["custom-current", status.target_name, status.custom?.url || ""]] : [];
  const options = [...targets.slice(0, 3), ...custom, ...targets.slice(3)];
  const key = JSON.stringify(options);
  if (select.dataset.options !== key) {
    select.dataset.options = key;
    select.replaceChildren(...options.map(([value, label, note]) => {
      const option = node("option", "", label);
      option.value = value; option.title = note;
      return option;
    }));
  }
  if (!chat.targetBusy && current) select.value = current === "custom" && custom.length ? "custom-current" : current;
  const name = options.find(o => o[0] === select.value)?.[1] || "";
  pick.classList.toggle("pending", Boolean(status.target_pending));
  pick.title = status.target_pending ? "Switching to " + name + " once the terminal takes it…" : "Chat: " + name;
  pick.hidden = !chat.available || !targets.length;
}

async function pickTarget(data) {
  chat.targetBusy = true; controls(); notice();
  try { await post("/api/chat/target", data); return true; }
  catch (e) { if ($("dialog").open) { $("dialog-error").textContent = e.message; $("dialog-error").hidden = false; } else notice(e.message, true); return false; }
  finally { chat.targetBusy = false; await pollChat(); }
}

function openSiteDialog() {
  const custom = chat.status.custom || {};
  $("site-url").value = custom.url || "";
  for (const input of document.querySelectorAll("[data-selector]")) input.value = custom.selectors?.[input.dataset.selector] || "";
  $("site-selectors").open = Object.values(custom.selectors || {}).some(Boolean);
  showPanel("site");
  $("site-url").focus();
}

function renderMode(status) {
  const pick = $("chat-mode-pick"), select = $("chat-mode"), modes = status.modes || [];
  if (modes.length && select.options.length !== modes.length) {
    select.replaceChildren(...modes.map(([value, label, note]) => {
      const option = node("option", "", label);
      option.value = value; option.title = note;
      return option;
    }));
  }
  if (status.mode && !chat.modeBusy) select.value = status.mode;
  const current = modes.find(m => m[0] === select.value);
  pick.title = current ? "Approval mode: " + current[2] : "Approval mode";
  pick.classList.toggle("auto", select.value === "auto");
  pick.hidden = !chat.available || !status.mode;
}

async function answerApproval(id, decision, actions) {
  const buttons = actions.querySelectorAll("button");
  for (const button of buttons) button.disabled = true;
  notice();
  try {
    await post("/api/chat/approval", {id, decision});
    setTimeout(pollChat, 250);  // the relay picks the answer up within a moment
  } catch (e) {
    notice(e.message, true);
    for (const button of buttons) button.disabled = false;
    await pollChat();
  }
}

const noticeActions = {resend: "Send again", resume: "Turn the autopilot on"};

// The recovery menu: what the terminal's R, P and G keys do, and sending the last message again.
function renderRecover(status) {
  const pick = $("chat-recover-pick"), select = $("chat-recover"), actions = status.actions || [];
  const key = JSON.stringify(actions);
  if (select.dataset.options !== key) {
    select.dataset.options = key;
    const placeholder = node("option", "", "Recover…");
    placeholder.value = "";
    select.replaceChildren(placeholder, ...actions.map(([value, label]) => {
      const option = node("option", "", label);
      option.value = value;
      return option;
    }));
  }
  select.value = "";
  select.disabled = !chat.available || Boolean(chat.acting);
  pick.hidden = !chat.available || !actions.length;
}

async function runAction(action) {
  if (!action || chat.acting) return;
  chat.acting = true; renderChat(); notice();
  try {
    await post("/api/chat/action", {action});
    setTimeout(pollChat, 500);  // the terminal acts on it within a moment
  } catch (e) { notice(e.message, true); }
  finally { chat.acting = false; renderChat(); }
}

async function finishAnswer() {
  chat.finishing = true; $("chat-finish").disabled = true; notice();
  try {
    await post("/api/chat/finish", {});
    setTimeout(pollChat, 500);  // the answer arrives within a moment
    // If it does not, the page has stopped answering: pressing again says so, and stops the wait.
    setTimeout(() => { chat.finishing = false; renderChat(); }, 10000);
  } catch (e) {
    chat.finishing = false; notice(e.message, true);
    await pollChat();
  }
}

async function setMode() {
  chat.modeBusy = true; controls(); notice();
  try { await post("/api/chat/mode", {mode:$("chat-mode").value}); }
  catch (e) { notice(e.message, true); }
  finally { chat.modeBusy = false; await pollChat(); }
}

async function pollChat() {
  clearTimeout(chat.timer);
  if (chat.polling) return;
  chat.polling = true;
  let again = true;
  try {
    const data = await request("/api/chat?since=" + chat.rev);
    const wasAvailable = chat.available;
    chat.available = data.available;
    if (!data.available) {
      again = false;
      if (wasAvailable !== false) renderChat(true);
      return;
    }
    if (data.rev < chat.rev) {  // a different relay session: start over
      chat.rev = 0; chat.loaded = false; chat.entries.clear(); chat.nodes.clear(); $("chat-log").replaceChildren();
      return;
    }
    chat.rev = data.rev; chat.status = data.status;
    for (const e of data.entries) chat.entries.set(e.id, e);
    if (!chat.loaded) chat.seen = Math.max(0, ...chat.entries.keys());  // history from before this page opened is not new
    chat.loaded = true;
    renderChat(data.entries);
  } catch (e) {
    chat.status = {delivery:"offline", label:"Cannot reach the relay session. Is the terminal still open?"};
    renderChat();
  } finally {
    chat.polling = false;
    const watching = (state.view === "chat" && !document.hidden) || chat.waiting;
    if (again) chat.timer = setTimeout(pollChat, watching ? 1200 : 5000);
  }
}

async function sendChat(newChat = false) {
  const text = $("chat-input").value.trim();
  if (chat.sending || !chat.available || (!text && !newChat)) return;
  chat.sending = true; controls(); notice();
  try {
    await post("/api/chat", {text, new_chat:newChat});
    $("chat-input").value = "";
  } catch (e) { notice(e.message, true); }
  finally {
    chat.sending = false; controls();
    const log = $("chat-log");
    log.scrollTop = log.scrollHeight;
    await pollChat();
    $("chat-input").focus();
  }
}

// ------------------------------------------------------------------ events

$("nav-tree").onclick = () => switchView("tree");
$("nav-history").onclick = () => switchView("history");
$("nav-chat").onclick = () => switchView("chat");
$("refresh").onclick = () => { notice(); refresh(); };
$("filter").oninput = () => { if (state.repo) renderList(); };
$("message").oninput = controls;
$("commit-form").onsubmit = e => {
  e.preventDefault();
  if (!$("commit").disabled) mutate(() => postAction("commit", {message:$("message").value, indexVersion:state.repo.indexVersion}), () => { $("message").value = ""; });
};
$("fetch").onclick = () => mutate(() => postAction("fetch"));
$("pull").onclick = () => mutate(() => postAction("pull", {branch:state.repo.branch}));
$("push-open").onclick = () => {
  const r = state.repo;
  if (!r.target) return;
  state.push = {target:r.target, head:r.head, branch:r.branch};
  $("push-detail").textContent = "Push " + r.branch + " (" + r.head.slice(0,8) + ") to " + r.target.remote + "/" + r.target.branch + "?";
  showPanel("push");
};
$("push-submit").onclick = () => mutate(() => postAction("push", state.push), () => $("dialog").close());
$("branch-open").onclick = openBranches;
$("branch-name").oninput = controls;
$("branch-form").onsubmit = e => {
  e.preventDefault();
  if (!$("branch-create").disabled) mutate(() => postAction("create_branch", {branch:$("branch-name").value}), () => $("dialog").close());
};
$("discard-submit").onclick = () => mutate(() => postAction("discard", state.discard), () => $("dialog").close());
$("chat-input").oninput = controls;
$("chat-input").onkeydown = e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendChat(); }
};
$("chat-form").onsubmit = e => { e.preventDefault(); sendChat(); };
$("chat-new").onclick = () => sendChat(true);
$("chat-finish").onclick = finishAnswer;
$("chat-resume").onclick = () => runAction("resume");
$("chat-recover").onchange = e => runAction(e.target.value);
$("chat-mode").onchange = setMode;
$("chat-target").onchange = () => {
  const value = $("chat-target").value;
  if (value === "custom") { renderTarget(chat.status); openSiteDialog(); }  // the picker shows the current chat until one is set
  else if (value !== "custom-current") pickTarget({target:value});
};
$("site-form").onsubmit = async e => {
  e.preventDefault();
  const selectors = {};
  for (const input of document.querySelectorAll("[data-selector]")) if (input.value.trim()) selectors[input.dataset.selector] = input.value.trim();
  if (await pickTarget({target:"custom", url:$("site-url").value.trim(), selectors})) $("dialog").close();
};
$("upload-open").onclick = () => openUpload();
$("picker").onchange = e => setUploads(e.target.files);
$("upload-submit").onclick = () => mutate(async () => {
  let uploaded = 0;
  while (state.pendingFiles.length) {
    const file = state.pendingFiles[0];
    if (file.size > 16 * 1024 * 1024) throw Error(file.name + " exceeds the 16 MiB limit.");
    await request("/api/upload?" + new URLSearchParams({name:file.name}), {
      method:"POST", headers:{"X-Workspace-Request":"1", "Content-Type":"application/octet-stream"}, body:file});
    state.pendingFiles.shift(); uploaded++; updateUploadList();
  }
  return {message:uploaded + (uploaded === 1 ? " file added" : " files added") + " to the working tree."};
}, () => { $("dialog").close(); switchView("tree"); });
window.addEventListener("dragover", e => {
  if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); $("dropzone").classList.add("dragging"); }
});
window.addEventListener("dragleave", () => $("dropzone").classList.remove("dragging"));
window.addEventListener("drop", e => {
  if (!e.dataTransfer.types.includes("Files")) return;
  e.preventDefault(); $("dropzone").classList.remove("dragging");
  if (state.repo && !state.busy) openUpload(e.dataTransfer.files);
});
$("wrap").onclick = () => $("wrap").setAttribute("aria-pressed", String($("diff").classList.toggle("wrap-lines")));
for (const layout of ["unified", "split"]) {
  $(layout).onclick = () => {
    diffLayout = layout;
    for (const id of ["unified", "split"]) $(id).setAttribute("aria-pressed", String(id === layout));
    if (currentPatch) renderDiff(currentPatch);
  };
}
$("shortcuts").onclick = () => showPanel("help");
window.addEventListener("keydown", e => {
  if ($("dialog").open) return;
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && e.target === $("message")) { e.preventDefault(); $("commit-form").requestSubmit(); return; }
  if (e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|TEXTAREA)$/.test(e.target.tagName)) return;
  if (e.key === "/") { e.preventDefault(); (state.view === "chat" ? $("chat-input") : $("filter")).focus(); }
  if (e.key.toLowerCase() === "b") { e.preventDefault(); openBranches(); }
  if (e.key.toLowerCase() === "r" && !state.busy) refresh();
});
window.addEventListener("focus", () => {
  if (!state.busy && !$("dialog").open) refresh();
  if (chat.available) pollChat();
});
controls(); refresh(); pollChat();
