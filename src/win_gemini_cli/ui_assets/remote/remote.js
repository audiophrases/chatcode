"use strict";
const $ = id => document.getElementById(id);
const node = (tag, text) => {
  const item = document.createElement(tag);
  item.textContent = text;
  return item;
};
let current = "", revision = 0, generation = 0, timer, installPrompt;
let token = localStorage.getItem("remoteToken") || "";
const drafts = new Map(), commitDrafts = new Map();
let owner = false, projects = [], starting = false, pcName = "";

function error(text = "") {
  $("error").textContent = text;
  $("error").hidden = !text;
}

async function api(path, body, timeoutOverride) {
  const binary = body instanceof File;
  const timeout = binary || body?.images?.length ? 75000 : path === "/start" ? 22000 : 10000;
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: {"X-ChatCode-Remote": "1", "Content-Type": binary ? "application/octet-stream" : "application/json", Authorization: "Bearer " + token},
    body: binary ? body : body && JSON.stringify(body), signal: AbortSignal.timeout(timeoutOverride ?? timeout), cache: "no-store",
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
  commitDrafts.clear();
  photos.clear();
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
  if (typeof clearGit === "function") clearGit();
  $("git-panel").close();
  $("diff-panel").close();
  $("menu").close();
  $("controls").hidden = true;
  $("controls").disabled = false;
  $("feedback").hidden = true;
  $("project").textContent = session?.folder || "";
  $("draft").value = drafts.get(current) || "";
  $("draft").disabled = !current;
  $("attachments").close();
  renderPhotos();
  $("messages").replaceChildren();
  $("list").replaceChildren();
  $("empty").hidden = true;
  $("status").textContent = "Connecting…";
  $("send").disabled = true;
  error();
  if (token) poll(generation);
}

function sessions(items) {
  const match = /^#session=([0-9a-f]{32})$/.exec(location.hash);
  if (match) {
    history.replaceState(null, "", "/");
    const selected = items.find(item => item.id === match[1]);
    if (selected) return show(selected);
    error("This session has ended.");
  }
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
  const meta = node("small", [entry.role, entry.state].filter(Boolean).join(" · "));
  if (Number.isFinite(entry.time)) {
    const date = new Date(entry.time * 1000);
    if (Number.isFinite(date.getTime())) {
      const stamp = node("time", date.toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"}));
      stamp.dateTime = date.toISOString();
      stamp.title = date.toLocaleString();
      meta.append(" · ", stamp);
    }
  }
  card.append(meta);
  if (entry.role === "assistant") {
    const body = node("div", "");
    answerBody(body, entry, $("messages"));
    card.append(body);
  } else card.append(entry.text || "");
  for (const src of entry.images || []) {
    if (!src.startsWith("data:image/jpeg;base64,")) continue;
    const image = node("img", "");
    image.src = src;
    image.alt = "Attached image";
    card.append(image);
  }
  if (entry.role === "notice" && Array.isArray(entry.actions) && entry.actions.length) {
    card.dataset.actions = JSON.stringify(entry.actions.filter(action => typeof action === "string"));
    const row = node("div", "");
    row.className = "notice-actions";
    card.append(row);
  }
  for (const call of entry.calls || []) {
    const details = node("details", "");
    const exit = Number.isInteger(call.exit_code) ? " · Exit " + call.exit_code : "";
    details.append(node("summary", call.tool + " · " + String(call.status || "pending").toUpperCase() + exit), node("pre", call.args));
    if (call.error) details.append(node("pre", call.error));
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
  run_held: "Run the held tool calls on this PC? The chat sent them for another session.",
  run_again: "Run the same tool calls again? They already ran once.",
  link_held: "Link the chat that sent the held tool calls to this session, and run them?",
  retag: "Ask the chat to send its tool calls with this session's tag?",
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

let offered = {};
// True when the controls on offer changed.
function updateControls(controls = {}) {
  const options = $("options"), key = JSON.stringify(controls);
  offered = controls;
  $("controls").hidden = !Object.keys(controls).length;
  if ($("controls").hidden) $("menu").close();
  if (options.dataset.key === key) return false;
  options.dataset.key = key;
  options.replaceChildren(...Object.entries(controls).map(([action, label]) => {
    const button = node("button", label);
    button.onclick = () => control(action, label);
    return button;
  }));
  return true;
}

// The newest notice that suggests what to do, with nothing said in the chat since, carries those of its suggestions
// that the session offers now as buttons. An older one's would act on a newer message than the one it is about.
function noticeActions() {
  const notices = [...$("messages").querySelectorAll("article.notice[data-actions]")];
  for (const row of $("messages").querySelectorAll(".notice-actions")) row.replaceChildren();
  let latest = notices.at(-1);
  for (let next = latest?.nextElementSibling; latest && next; next = next.nextElementSibling)
    if (next.matches("article.user, article.assistant")) latest = null;
  if (!latest) return;
  const buttons = JSON.parse(latest.dataset.actions).filter(action => Object.hasOwn(offered, action)).map(action => {
    const button = node("button", offered[action]);
    button.onclick = () => control(action, offered[action]);
    return button;
  });
  latest.querySelector(".notice-actions").replaceChildren(...buttons);
}

function transcript(data) {
  const box = $("messages"), status = data.status;
  const changed = updateControls(status.controls);
  const follow = box.scrollHeight - box.clientHeight - box.scrollTop < 70;
  $("status").textContent = [status.target_name, status.mode, status.label, status.waiting?.text].filter(Boolean).join(" · ") || "Connected";
  for (const entry of data.entries) {
    const old = $("entry-" + entry.id), card = message(entry, current);
    if (old) old.replaceWith(card);
    else box.append(card);
  }
  const waiting = status.waiting, previous = $("entry-draft");
  let draftChanged = Boolean(previous);
  if (waiting?.draft) {
    const entry = {id: "draft", role: "assistant", state: "writing", text: waiting.draft,
      html: waiting.draft_html, visuals: waiting.visuals};
    const card = previous || message(entry, current);
    draftChanged = !previous || answerBody(card.lastElementChild, entry, box);
    if (box.lastElementChild !== card) box.append(card);
  } else previous?.remove();
  while (box.childElementCount > 200) box.firstElementChild.remove();
  // Rebuilt only when something changed, so that a button is not replaced under a finger.
  if (changed || data.entries.length) noticeActions();
  if (follow && (data.entries.length || draftChanged)) box.scrollTop = box.scrollHeight;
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
const photos = new Map();
let pickerSession;
function renderPhotos() {
  const files = photos.get(current) || [];
  $("photos").hidden = !files.length;
  $("photos").replaceChildren(...files.map((file, index) => {
    const button = node("button", ""), image = node("img", "");
    image.alt = file.name;
    image.src = file.url;
    button.setAttribute("aria-label", "Remove " + file.name);
    button.append(image, node("span", "×"));
    button.onclick = () => {
      files.splice(index, 1);
      renderPhotos();
    };
    return button;
  }));
}
function readPhoto(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({name: file.name, url: reader.result});
    reader.onerror = () => reject(new Error("Cannot read " + file.name));
    reader.readAsDataURL(file);
  });
}
function busy(value) {
  $("composer").dataset.busy = value ? "1" : "";
  $("send").disabled = $("attach").disabled = $("back").disabled = value;
  $("photos").inert = value;
}
$("attach").onclick = () => $("attachments").showModal();
$("cancel-attach").onclick = () => $("attachments").close();
for (const type of ["images", "file"]) {
  $("choose-" + type).onclick = () => {
    $("attachments").close();
    pickerSession = current;
    $(type).value = "";
    $(type).click();
  };
}
async function addPhotos(files) {
  const id = current, pending = photos.get(id) || [];
  if (!id || $("attach").disabled || !files.length) return;
  if (pending.length + files.length > 4) return error("Attach at most four images.");
  if (files.some(f => !f.type.startsWith("image/") || f.size > 10 * 1024 * 1024))
    return error("Choose images up to 10 MiB each.");
  busy(true);
  error();
  try {
    const loaded = await Promise.all(files.map(readPhoto));
    if (current === id) photos.set(id, pending.concat(loaded));
    renderPhotos();
  } catch (e) {
    error(e.message);
  } finally {
    busy(false);
  }
}
$("images").onchange = () => {
  if (pickerSession === current) addPhotos([...$("images").files]);
};
$("draft").onpaste = event => {
  const images = [...event.clipboardData.files].filter(f => f.type.startsWith("image/"));
  if (images.length) {
    event.preventDefault();
    addPhotos(images);
  }
};
$("file").onchange = async () => {
  const file = $("file").files[0], id = current;
  if (!file || !id || pickerSession !== id) return;
  if (file.size > 16 * 1024 * 1024) return error("Files must be 16 MiB or smaller.");
  if (!confirm("Copy " + file.name + " to the repository root for " + $("project").textContent + "?")) return;
  busy(true);
  error();
  $("feedback").hidden = false;
  $("feedback").textContent = "Uploading…";
  try {
    const result = await api("/session/" + id + "/upload?" + new URLSearchParams({name: file.name}), file);
    if (current === id) $("feedback").textContent = result.message;
  } catch (e) {
    $("feedback").hidden = true;
    if (current === id) error(e.message);
  } finally {
    busy(false);
  }
};
$("composer").onsubmit = async event => {
  event.preventDefault();
  const id = current, text = $("draft").value;
  const images = (photos.get(id) || []).map(file => file.url);
  if (!id || (!text.trim() && !images.length) || $("send").disabled) return;
  error();
  busy(true);
  try {
    await api("/session/" + id + "/chat", {text, images});
    photos.delete(id);
    renderPhotos();
    if (current === id && $("draft").value === text) $("draft").value = "";
    if (drafts.get(id) === text) drafts.delete(id);
  } catch (e) {
    if (id === current) error(e.message + " Check the conversation before resending.");
  } finally {
    busy(false);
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
// Each PC has its own hub, page and phone app: its name tells them apart.
function named(name) {
  pcName = typeof name === "string" ? name : "";
  $("pc-name").textContent = pcName || "Remote";
  document.title = "ChatCode " + (pcName || "Remote");
}
const renamedNote = name => "This PC is now " + name + ". If its app is already on your home screen, it can keep " +
  "the old name for a while: to rename it now, remove the app and install it again.";
$("rename").onclick = async () => {
  const name = prompt("Name this PC, for example Laptop or Desktop. Its phone app, page and alerts show this name.", pcName);
  if (name === null || name.trim() === pcName) return;
  error();
  $("rename").disabled = true;
  try {
    named((await api("/name", {name})).pc);
    if (matchMedia("(display-mode: standalone)").matches) {
      $("pc-info").textContent = renamedNote(pcName);
      $("pc-info").hidden = false;
    } else {
      // Chrome reads the manifest once per page load: reload so that Install uses the new name.
      sessionStorage.setItem("renamed", pcName);
      location.reload();
    }
  } catch (e) {
    error(e.message);
  } finally {
    $("rename").disabled = false;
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
window.addEventListener("hashchange", () => {
  if (owner && location.hash.startsWith("#session=")) show();
});

function alertState(enabled, message) {
  $("alerts").textContent = enabled ? "Alerts on" : "Enable alerts";
  $("alerts").setAttribute("aria-pressed", String(enabled));
  $("alert-info").hidden = !message;
  $("alert-info").textContent = message || "";
}

async function setupAlerts() {
  if (!("serviceWorker" in navigator && "PushManager" in window && "Notification" in window)) {
    alertState(false, "For background alerts, open Remote in Chrome on Android.");
    return;
  }
  try {
    const registration = await navigator.serviceWorker.ready;
    const manager = registration.pushManager;
    let subscription = await manager.getSubscription();
    const status = subscription && await api("/push", {subscription});
    alertState(Boolean(status?.enabled));
    $("alerts").hidden = false;
    $("alerts").onclick = async () => {
      $("alerts").disabled = true;
      try {
        if ($("alerts").getAttribute("aria-pressed") === "true") {
          if (!confirm("Turn off alerts for all sessions on this device?")) return;
          await api("/push", {subscription, enabled:false});
          await subscription.unsubscribe();
          subscription = null;
          alertState(false, "Alerts off on this device.");
          return;
        }
        if (await Notification.requestPermission() !== "granted")
          throw new Error("Allow notifications in Chrome and Android settings, then try again.");
        const {key} = await api("/push");
        const bytes = Uint8Array.from(atob(key.replace(/-/g, "+").replace(/_/g, "/") + "="), c => c.charCodeAt(0));
        if (subscription && !bytes.every((b, i) => new Uint8Array(subscription.options.applicationServerKey)[i] === b)) {
          await subscription.unsubscribe();
          subscription = null;
        }
        subscription ||= await manager.subscribe({userVisibleOnly:true, applicationServerKey:bytes});
        await api("/push", {subscription, enabled:true}, 20000);
        alertState(true, "Test alert sent. Tap Alerts on to disable notifications.");
      } catch (e) {
        $("alert-info").hidden = false;
        $("alert-info").textContent = e.message;
      } finally {
        $("alerts").disabled = false;
      }
    };
  } catch (e) {
    alertState(false, "Cannot check alerts. " + e.message);
  }
}
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() =>
  alertState(false, "Cannot register notifications. Reload to try again."));
async function connect() {
  try {
    const access = await api("/access");
    owner = access.owner;
    named(access.pc);
    const renamed = sessionStorage.getItem("renamed");
    if (renamed) {
      sessionStorage.removeItem("renamed");
      $("pc-info").textContent = renamedNote(renamed);
      $("pc-info").hidden = false;
    }
    if (owner) { token = "tailscale"; setupAlerts(); }
    show();
  } catch (e) {
    error(e.message + " Retrying…");
    setTimeout(connect, 5000);
  }
}
connect();
