// An unpacked extension can change without a version bump. Keep the last fingerprint
// across service worker suspension and browser restarts, separately in each profile.
const files = [
  'manifest.json', 'src/background.js', 'src/updates.js', 'src/shared.js', 'src/inspector.js',
  'src/markdown.js', 'src/neon.js', 'src/neon-page.js', 'src/web-chat.js',
  'src/popup.html', 'src/popup.css', 'src/popup.js',
  'icons/icon16.png', 'icons/icon32.png', 'icons/icon48.png', 'icons/icon128.png',
];

async function snapshot() {
  const buffers = await Promise.all(files.map(async path => {
    const response = await fetch(chrome.runtime.getURL(path), { cache: 'no-store' });
    if (!response.ok) throw new Error('Cannot read ' + path);
    const data = await response.arrayBuffer();
    if (!data.byteLength) throw new Error('Empty file ' + path);
    return data;
  }));
  const manifest = JSON.parse(new TextDecoder().decode(buffers[0]));
  if (!manifest.version || manifest.manifest_version !== 3) throw new Error('Incomplete manifest');
  const hashes = await Promise.all(buffers.map(data => crypto.subtle.digest('SHA-256', data)));
  const fingerprint = hashes.map(hash => btoa(String.fromCharCode(...new Uint8Array(hash)))).join('');
  return { fingerprint, version: manifest.version };
}

export function createUpdateCheck({ busy, waitingForGemini }) {
  let checking = false;
  return async function checkForUpdate() {
    if (checking) return;
    checking = true;
    try {
      const { loadedFiles } = await chrome.storage.local.get({ loadedFiles: null });
      const { fingerprint, version } = await snapshot();
      if (fingerprint === loadedFiles) return;
      if (!loadedFiles && version === chrome.runtime.getManifest().version) {
        await chrome.storage.local.set({ loadedFiles: fingerprint });
        return;
      }
      // A checkout may still be writing files. Require two identical reads.
      if (busy()) return;
      await new Promise(resolve => setTimeout(resolve, 2000));
      if ((await snapshot()).fingerprint !== fingerprint || busy() || await waitingForGemini()) return;
      // Record before reload to avoid a loop. A request can start during the storage write.
      await chrome.storage.local.set({ loadedFiles: fingerprint });
      if (busy()) {
        await chrome.storage.local.set({ loadedFiles });
        return;
      }
      chrome.runtime.reload();
    } catch (error) {
      console.warn('chatcode update check failed, retrying on the next alarm', error);
    } finally {
      checking = false;
    }
  };
}
