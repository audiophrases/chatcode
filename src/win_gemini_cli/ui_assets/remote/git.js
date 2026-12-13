"use strict";

let repository, gitVersion = 0;
function clearGit() {
  gitVersion++;
  diffVersion++;
  repository = null;
  for (const id of ["git-title", "git-tools", "git-status", "branch-list", "changes", "commits", "diff-text", "diff-title"])
    $(id).replaceChildren();
  $("commit-message").value = "";
  $("git-branches").open = $("git-history").open = false;
}

function gitButton(label, click, disabled = false) {
  const button = node("button", label);
  button.type = "button";
  button.onclick = click;
  button.disabled = disabled;
  return button;
}

function gitStatus(text, failed = false) {
  $("git-status").textContent = text;
  $("git-status").classList.toggle("failed", failed);
}

async function refreshGit(body) {
  const id = current, version = ++gitVersion;
  const path = "/session/" + id + "/git";
  const active = () => current === id && version === gitVersion && $("git-panel").open;
  $("git-body").inert = true;
  $("git-refresh").disabled = true;
  gitStatus(body ? "Running Git…" : "Loading working tree…");
  let message = "", failed = false;
  try {
    if (body) {
      try {
        message = (await api(path, body, 210000)).message;
        if (body.action === "commit") commitDrafts.delete(id);
      } catch (e) {
        message = e.message;
        failed = true;
      }
    }
    if (!active()) return;
    const state = await api(path, null, 210000);
    if (!active()) return;
    if (!state.git) throw new Error(state.error || "This folder has no Git repository.");
    repository = state;
    renderGit(state);
    gitStatus(message || (state.files.length ? "" : "Working tree clean"), failed);
    if (failed) $("git-panel").scrollTop = 0;
  } catch (e) {
    if (active()) {
      $("git-body").hidden = true;
      gitStatus([message, e.message].filter(Boolean).join("\n"), true);
    }
  } finally {
    if (active()) {
      $("git-body").inert = false;
      $("git-refresh").disabled = false;
    }
  }
}

function renderGit(repo) {
  $("git-body").hidden = false;
  $("git-title").textContent = repo.name + " · " + repo.branch;
  const {branch, head, target, upstream} = repo;
  const destination = target && target.remote + "/" + target.branch;
  $("git-tools").replaceChildren(
    gitButton("Fetch", () => refreshGit({action:"fetch"})),
    gitButton("Pull ↓" + repo.behind, () => {
      if (confirm("Fast-forward " + branch + " from " + upstream + "?")) refreshGit({action:"pull", branch});
    }, !upstream),
    gitButton("Push ↑" + repo.ahead, () => {
      if (confirm("Push " + branch + " (" + head.slice(0,8) + ") to " + destination + "?"))
        refreshGit({action:"push", branch, head, target});
    }, !target || head === "(initial)" || (!!upstream && !repo.ahead))
  );
  $("branch-list").replaceChildren(gitButton("＋ New branch", () => {
    const name = prompt("Create and switch to a branch from " + branch);
    if (name?.trim()) refreshGit({action:"create_branch", branch:name.trim()});
  }), ...repo.branches.map(name => gitButton(name, () => {
    if (confirm("Switch from " + branch + " to " + name + "?")) refreshGit({action:"switch", branch:name});
  }, name === branch)));
  $("changes").replaceChildren();
  for (const staged of [false, true]) {
    const field = staged ? "index" : "work", action = staged ? "unstage" : "stage";
    const files = repo.files.filter(file => file[field] !== ".");
    if (!files.length) continue;
    const heading = node("div", "");
    heading.className = "git-row";
    const verb = staged ? "Unstage" : "Stage";
    heading.append(node("strong", (staged ? "Staged" : "Working changes") + " · " + files.length),
      gitButton(verb + " all", () => {
        if (confirm(verb + " all current changes in " + repo.name + "?")) refreshGit({action:action + "_all"});
      }));
    $("changes").append(heading);
    for (const file of files) {
      const row = node("div", ""), path = file.path;
      row.className = "git-row";
      row.append(gitButton(file[field] + "  " + path, () => showDiff(staged ? "staged" : "working", path, path)),
        gitButton(verb, () => refreshGit({action, path})));
      $("changes").append(row);
    }
  }
  $("commit-form").hidden = !repo.files.some(file => file.index !== ".");
  $("commit-message").value = commitDrafts.get(current) || "";
  $("commits").replaceChildren(...repo.history.map(commit =>
    gitButton(commit.short + " · " + commit.subject + " — " + commit.author,
      () => showDiff("history", commit.id, commit.subject))));
  $("git-history").hidden = !repo.history.length;
}

let diffVersion = 0;
async function showDiff(scope, path, title) {
  const version = ++diffVersion, output = $("diff-text");
  $("diff-title").textContent = title;
  output.textContent = "Loading…";
  $("diff-panel").showModal();
  $("diff-panel").scrollTop = 0;
  try {
    const diff = await api("/session/" + current + "/diff?" + new URLSearchParams({scope, path}), null, 210000);
    if (version !== diffVersion) return;
    output.replaceChildren(...(diff.text || "No text changes").split("\n").map(line => {
      const span = node("span", line || " ");
      span.className = line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : line.startsWith("@@") ? "hunk" : "";
      return span;
    }));
    if (diff.truncated) output.append("Preview truncated");
  } catch (e) {
    if (version === diffVersion) output.textContent = e.message;
  }
}

$("git-open").onclick = () => {
  $("git-title").textContent = "Git";
  $("git-body").hidden = true;
  $("git-panel").showModal();
  $("git-panel").scrollTop = 0;
  refreshGit();
};
$("git-close").onclick = () => $("git-panel").close();
$("diff-close").onclick = () => $("diff-panel").close();
$("git-refresh").onclick = () => refreshGit();
$("commit-message").oninput = () => commitDrafts.set(current, $("commit-message").value);
$("commit-form").onsubmit = event => {
  event.preventDefault();
  const message = $("commit-message").value.trim();
  if (message && confirm("Commit staged changes on " + repository.branch + "?\n\n" + message))
    refreshGit({action:"commit", message, indexVersion:repository.indexVersion});
};
