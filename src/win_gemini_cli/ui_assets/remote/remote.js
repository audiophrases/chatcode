"use strict";
const $ = id => document.getElementById(id);
const node = (tag, text) => {
  const item = document.createElement(tag);
  item.textContent = text;
  return item;
};
let current = "", revision = 0, generation = 0, timer, installPrompt;
let token = localStorage.getItem("remoteToken") || "";
const drafts = new Map();
let owner = false, projects = [], starting = false;

function error(text = "") {
  $("error").textContent = text;
  $("error").hidden = !text;
}

async function api(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: {"X-ChatCode-Remote": "1", "Content-Type": "application/json", Authorization: "Bearer " + token},
    body: body && JSON.stringify(body), signal: AbortSignal.timeout(path === "/start" ? 22000 : 10000), cache: "no-store",
  });
  const result = await response.json();
  if (response.status === 403 && path !== "/pair" && path !== "/access" && !owner) forget();
  if (!response.ok) throw new Error(result.error || "Request failed.");
  return result;
}

function forget() {
  token = "";
  localStorage.removeItem("remoteToken");
  drafts.clear();
  current = "";
  show();
}

function show(session) {
  clearTimeout(timer);
  generation++;
  if (current) drafts.set(current, $("draft").value);
  current = session?.id || "";
  revision = 0;
  $("login").hidden = Boolean(token);
  $("leave").hidden = !token || owner;
  $("projects").hidden = true;
  $("dashboard").hidden = !token || Boolean(current);
  $("chat").hidden = !current;
  $("menu").close();
  $("controls").hidden = true;
  $("controls").disabled = false;
  $("feedback").hidden = true;
  $("project").textContent = session?.folder || "";
  $("draft").value = drafts.get(current) || "";
  $("draft").disabled = !current;
  $("messages").replaceChildren();
  $("list").replaceChildren();
  $("empty").hidden = true;
  $("status").textContent = "Connecting…";
  $("send").disabled = true;
  error();
  if (token) poll(generation);
}

function sessions(items) {
  $("empty").hidden = Boolean(items.length);
  const cards = items.map(s => {
    const card = node("button", "");
    card.className = "card";
    card.append(node("strong", s.folder), node("span", s.tag + (s.connected ? " · Chrome connected" : " · Check bridge")), node("b", "Join ›"));
    card.onclick = () => show(s);
    return card;
  });
  $("list").replaceChildren(...cards);
}

function message(entry, id) {
  const card = node("article", "");
  card.className = entry.role;
  card.id = "entry-" + entry.id;
  card.append(node("small", [entry.role, entry.state].filter(Boolean).join(" · ")), entry.text || "");
  for (const call of entry.calls || []) {
    const details = node("details", "");
    details.append(node("summary", call.tool + " · " + call.status), node("pre", call.args));
    card.append(details);
  }
  if (entry.role === "approval") {
    card.append(node("strong", entry.tool), node("pre", [entry.args, ...(entry.reasons || []), entry.preview].filter(Boolean).join("\n")));
    if (entry.state === "waiting") {
      if (!entry.web || entry.high_danger) card.append(node("p", "Approval requires the PC terminal."));
      for (const decision of ["no", "yes"]) {
        if (!entry.web || !entry.options.includes(decision) || (entry.high_danger && decision === "yes")) continue;
        const button = node("button", decision === "yes" ? "Allow once" : "Deny");
        if (decision === "yes") button.className = "primary";
        button.onclick = async () => {
          const buttons = card.querySelectorAll("button");
          buttons.forEach(b => b.disabled = true);
          try {
            await api("/session/" + id + "/approval", {id: entry.id, decision});
            button.textContent = "Answered";
          } catch (e) {
            buttons.forEach(b => b.disabled = false);
            if (id === current) error(e.message);
          }
        };
        card.append(button);
      }
    }
  }
  return card;
}

const warnings = {
  resend: "Resend the last message and any attachments? The task could run twice.",
  reload_chat: "Reload the desktop chat? This may interrupt an answer.",
  new_chat: "Start a fresh conversation in this session?",
  resume: "Resume autopilot and send any waiting message?",
  finish: "Use the answer received so far? It may be incomplete.",
};
$("controls").onclick = () => $("menu").showModal();
$("close-menu").onclick = () => $("menu").close();

async function control(action, label) {
  if (warnings[action] && !confirm(warnings[action])) return;
  const version = generation;
  $("menu").close();
  $("controls").disabled = true;
  $("feedback").hidden = true;
  error();
  try {
    await api("/session/" + current + "/control", {action});
    if (version !== generation) return;
    $("feedback").textContent = label + " requested";
    $("feedback").hidden = false;
    setTimeout(() => {
      if (version === generation) $("feedback").hidden = true;
    }, 3500);
  } catch (e) {
    if (version === generation) error(e.message);
  } finally {
    if (version === generation) $("controls").disabled = false;
  }
}

function updateControls(controls = {}) {
  const options = $("options"), key = JSON.stringify(controls);
  $("controls").hidden = !Object.keys(controls).length;
  if ($("controls").hidden) $("menu").close();
  if (options.dataset.key === key) return;
  options.dataset.key = key;
  options.replaceChildren(...Object.entries(controls).map(([action, label]) => {
    const button = node("button", label);
    button.onclick = () => control(action, label);
    return button;
  }));
}

function transcript(data) {
  const box = $("messages"), status = data.status;
  updateControls(status.controls);
  const follow = box.scrollHeight - box.clientHeight - box.scrollTop < 70;
  $("status").textContent = [status.target_name, status.mode, status.label, status.waiting?.text].filter(Boolean).join(" · ") || "Connected";
  for (const entry of data.entries) {
    const old = $("entry-" + entry.id), card = message(entry, current);
    if (old) old.replaceWith(card);
    else box.append(card);
  }
  while (box.childElementCount > 200) box.firstElementChild.remove();
  if (follow && data.entries.length) box.scrollTop = box.scrollHeight;
  revision = data.rev;
  $("send").disabled = $("composer").dataset.busy === "1";
}

async function poll(version) {
  if (version !== generation || !token) return;
  try {
    const result = await api(current ? "/session/" + current + "/chat?since=" + revision : "/sessions");
    if (version !== generation) return;
    if (current) transcript(result);
    else { projects = result.projects; sessions(result.sessions); }
    if ($("error").dataset.poll) {
      delete $("error").dataset.poll;
      error();
    }
  } catch (e) {
    if (version !== generation) return;
    $("send").disabled = true;
    $("error").dataset.poll = "1";
    error(e.message + " Retrying…");
  }
  if (version === generation) timer = setTimeout(() => poll(version), document.hidden ? 10000 : current ? 1500 : 4000);
}

async function startProject(body, label) {
  if (starting) return;
  starting = true;
  error();
  $("projects").inert = true;
  const original = label.textContent;
  label.textContent = "Starting…";
  try {
    show(await api("/start", body));
  } catch (e) {
    error(e.message);
  } finally {
    starting = false;
    $("projects").inert = false;
    label.textContent = original;
  }
}

async function browse(path) {
  const request = ++generation;
  error();
  $("picker").hidden = true;
  $("path").value = path;
  try {
    const data = await api("/folders", {path});
    if (request !== generation || starting || $("path").value !== path) return;
    $("path").value = data.path;
    $("go").textContent = data.path ? "Open" : "Browse PC";
    $("picker").hidden = false;
    $("up").hidden = $("start-folder").hidden = !data.path;
    $("up").onclick = () => browse(data.parent);
    $("start-folder").onclick = () => startProject({folder: data.path}, $("start-folder"));
    const children = data.folders.map(folder => {
      const button = node("button", (folder.split(/[\\/]/).pop() || folder) + " ›");
      button.onclick = () => browse(folder);
      return button;
    });
    $("folders").replaceChildren(...children);
    if (!children.length) $("folders").append(node("p", "No subfolders"));
    $("projects").scrollTop = 0;
  } catch (e) {
    if (request === generation) error(e.message);
  }
}
$("browse").onsubmit = event => {
  event.preventDefault();
  browse($("path").value.trim());
};
$("path").oninput = () => {
  $("picker").hidden = true;
  $("go").textContent = $("path").value ? "Open" : "Browse PC";
};

$("new").onclick = () => {
  $("picker").hidden = true;
  $("path").value = "";
  $("go").textContent = "Browse PC";
  generation++;
  clearTimeout(timer);
  error();
  $("dashboard").hidden = true;
  $("projects").hidden = false;
  $("no-projects").hidden = Boolean(projects.length);
  const buttons = projects.map(project => {
    const card = node("button", "");
    card.className = "card";
    card.append(node("strong", project.folder), node("span", project.parent), node("b", "Start ›"));
    card.onclick = () => startProject({project: project.id}, card.lastChild);
    return card;
  });
  $("choices").replaceChildren(...buttons);
};
$("cancel").onclick = () => show();

$("pair").onsubmit = async event => {
  event.preventDefault();
  try {
    const result = await api("/pair", {code: $("code").value.toLowerCase().replace(/\s/g, "")});
    token = result.token;
    localStorage.setItem("remoteToken", token);
    $("code").value = "";
    show();
  } catch (e) { error(e.message); }
};
$("composer").onsubmit = async event => {
  event.preventDefault();
  const id = current, text = $("draft").value;
  if (!id || !text.trim() || $("send").disabled) return;
  error();
  $("composer").dataset.busy = "1";
  $("send").disabled = true;
  try {
    await api("/session/" + id + "/chat", {text});
    if (current === id && $("draft").value === text) $("draft").value = "";
    if (drafts.get(id) === text) drafts.delete(id);
  } catch (e) {
    if (id === current) error(e.message + " Check the conversation before resending.");
  } finally {
    $("composer").dataset.busy = "";
    if (current === id) $("send").disabled = false;
  }
};
$("back").onclick = () => show();
$("leave").onclick = async () => {
  if (!confirm("Unpair this device? Restart the hub to get another pairing code.")) return;
  try {
    await api("/disconnect", {});
    forget();
  } catch {
    forget();
    error("Local access cleared. Stop the hub on your PC to revoke access.");
  }
};
window.addEventListener("beforeinstallprompt", event => {
  event.preventDefault();
  installPrompt = event;
  $("install").hidden = false;
});
$("install").onclick = () => {
  installPrompt.prompt();
  $("install").hidden = true;
};
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
async function connect() {
  try {
    owner = (await api("/access")).owner;
    if (owner) token = "tailscale";
    show();
  } catch (e) {
    error(e.message + " Retrying…");
    setTimeout(connect, 5000);
  }
}
connect();
