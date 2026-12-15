// Shared by the local transcript and the remote viewer. The relay renders Markdown with raw HTML disabled.
function answerBody(body, entry, log) {
  const html = typeof entry.html === "string" ? entry.html : null;
  const visuals = entry.visuals || [];
  const previous = body.answer;
  if (previous && previous.html === html && previous.text === entry.text &&
      visuals.length === previous.visuals.length && visuals.every((src, i) => src === previous.visuals[i])) return false;
  body.answer = {html, text: entry.text, visuals};
  body.classList.toggle("markdown", html !== null);
  if (html !== null) {
    body.innerHTML = html;
    for (const link of body.querySelectorAll("a[href]")) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
  } else body.textContent = entry.text || "";
  for (const [i, src] of visuals.entries()) {
    if (!/^data:image\/(jpeg|png|webp|gif);base64,/.test(src)) continue;
    const button = document.createElement("button"), image = document.createElement("img");
    button.className = "answer-visual";
    button.type = "button";
    image.alt = "Enlarge answer image " + (i + 1);
    image.onload = () => {
      if (log.scrollHeight - log.scrollTop - log.clientHeight <= image.offsetHeight + 40) log.scrollTop = log.scrollHeight;
    };
    image.src = src;
    button.append(image);
    button.onclick = () => {
      const dialog = document.createElement("dialog"), close = document.createElement("button");
      const download = document.createElement("a"), full = image.cloneNode();
      dialog.className = "answer-viewer";
      close.textContent = "Close";
      close.onclick = () => dialog.close();
      download.textContent = "Download";
      download.href = src;
      download.download = "answer-" + (i + 1) + "." + src.slice(11, src.indexOf(";"));
      dialog.append(close, download, full);
      dialog.onclose = () => dialog.remove();
      dialog.onclick = event => { if (event.target === dialog) dialog.close(); };
      document.body.append(dialog);
      dialog.showModal();
    };
    body.append(button);
  }
  if (entry.visuals_expired) body.append("Image no longer stored.");
  return true;
}
