// An answer as a chat page draws it, turned back into Markdown for chatcode's chat view and terminal, which would
// otherwise get the page's plain text: a table one cell per line, headings and lists flattened. Loaded where the
// answers are read: by the manifest beside src/neon.js on Gemini, and by src/background.js before src/web-chat.js
// runs in other chat sites' tabs. Both then call globalThis.__chatcodeMarkdown(element).
//
// It keeps what Markdown can say: headings, paragraphs, bold, italics, struck text, inline code, code blocks with their
// language, lists, tables, quotes, rules, links (web and mail only) and math as TeX. A row of a layout (ChatGPT's
// cards, Dec 2026: a label, a spacer and a number) becomes one line. Left out: what the page marks as not part of the
// answer (ChatGPT's data-markdown-copy="exclude": a code block's header and buttons), buttons, icons, pictures, and
// anything hidden.
(() => {
  const SKIP = 'script, style, svg, button, input, select, textarea, noscript, template, img, picture, video, audio, ' +
    'canvas, iframe, [hidden], [aria-hidden="true"]:not(.katex-html *), [data-markdown-copy="exclude"], .sr-only';
  const INLINE = new Set(['A', 'ABBR', 'B', 'BDI', 'BDO', 'BR', 'CITE', 'CODE', 'DATA', 'DEL', 'DFN', 'EM', 'FONT', 'I',
    'INS', 'KBD', 'LABEL', 'MARK', 'Q', 'S', 'SAMP', 'SMALL', 'SPAN', 'STRIKE', 'STRONG', 'SUB', 'SUP', 'TIME', 'U',
    'VAR', 'WBR']);
  // A code block's frame, holding its header (language, buttons) and the <pre>: ChatGPT's and Gemini's.
  const CODE_FRAME = '[data-code-block], [data-markdown-copy="code-block"]:not(pre), code-block';
  const ROW = '[data-d-component="row"], [data-d-direction="row"]';

  const skipped = el => el.matches(SKIP) || (() => {
    const style = getComputedStyle(el);
    return style.display === 'none' || style.visibility === 'hidden';
  })();
  const isInline = node => node.nodeType === Node.TEXT_NODE ||
    (node.nodeType === Node.ELEMENT_NODE && INLINE.has(node.tagName) && !node.matches('.katex-display'));
  // Text as Markdown would otherwise read it: its marks escaped, its runs of white space one space.
  const escape = s => s.replace(/\s+/g, ' ').replace(/([\\`*_[\]<])/g, '\\$1');
  const tex = el => el.querySelector('annotation[encoding="application/x-tex"]')?.textContent.trim() || '';
  // `text` wrapped in a mark (**, *, ~~), with the spaces at its ends kept outside, where Markdown wants them.
  const wrap = (text, mark) => {
    const [, lead, body, trail] = text.match(/^(\s*)([\s\S]*?)(\s*)$/);
    return body ? lead + mark + body + mark + trail : text;
  };
  const codeSpan = text => {
    const body = text.replace(/\s+/g, ' ');
    const ticks = '`'.repeat(Math.max(1, ...Array.from(body.matchAll(/`+/g), m => m[0].length + 1)));
    return ticks + (/^`|`$/.test(body) ? ' ' + body + ' ' : body) + ticks;
  };

  // The inline Markdown of `node`'s content (or of a list of nodes). In a heading (plain) bold is left out: the
  // heading is bold already.
  const inline = (node, plain = false) => {
    let out = '';
    for (const child of Array.isArray(node) ? node : node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) { out += escape(child.data); continue; }
      if (child.nodeType !== Node.ELEMENT_NODE || skipped(child)) continue;
      const tag = child.tagName;
      if (child.matches('.katex')) out += `$${tex(child)}$`;
      else if (tag === 'BR') out += '\n';
      else if (tag === 'CODE') out += codeSpan(child.textContent);
      else if (tag === 'STRONG' || tag === 'B') out += plain ? inline(child, plain) : wrap(inline(child), '**');
      else if (tag === 'EM' || tag === 'I') out += wrap(inline(child, plain), '*');
      else if (tag === 'DEL' || tag === 'S' || tag === 'STRIKE') out += wrap(inline(child, plain), '~~');
      else if (tag === 'A') {
        const text = inline(child, plain), href = child.href || '';
        out += /^(https?:|mailto:)/i.test(href) && text.trim()
          ? `[${text.trim()}](${href.replace(/[()\s]/g, c => encodeURIComponent(c))})` : text;
      } else if (INLINE.has(tag)) out += inline(child, plain);
      else out += ' ' + inline(child, plain) + ' '; // a block inside a line, as in a table cell
    }
    return out;
  };

  // A paragraph's lines, trimmed, with a mark that would start a heading, list or quote there escaped.
  const paragraph = text => text.split('\n').map(line => line.replace(/\s+/g, ' ').trim()
    .replace(/^(#{1,6}|[-+*>]|\d+[.)])(?=\s|$)/, m => m.replace(/[#\-+*>.)]/, '\\$&'))
    .replace(/^(=+|-+)$/, '\\$1')).filter(Boolean).join('\n');

  // The language a code block's header names ("JSON"), without its buttons and icons.
  const labelOf = frame => {
    const header = frame?.querySelector('[data-markdown-copy="exclude"], .code-block-decoration');
    if (!header) return '';
    const copy = header.cloneNode(true);
    copy.querySelectorAll('button, svg, mat-icon, [role="button"], [data-code-block-controls], .buttons')
      .forEach(node => node.remove());
    return copy.textContent.trim();
  };

  const fence = (pre, frame) => {
    const code = pre.querySelector('code') || pre;
    let lang = (code.className.match(/language-([\w+#.-]+)/) || [])[1] || code.dataset.language ||
      code.dataset.codeLanguage || pre.dataset.language || '';
    const label = labelOf(frame);
    if (!lang && /^[\w+#.-]{1,24}$/.test(label)) lang = label;
    const body = code.textContent.replace(/\n$/, '');
    const ticks = '`'.repeat(Math.max(3, ...Array.from(body.matchAll(/`+/g), m => m[0].length + 1)));
    return `${ticks}${lang.toLowerCase()}\n${body}\n${ticks}`;
  };

  const list = (el, ordered) => {
    let number = Number(el.getAttribute('start')) || 1;
    const items = [];
    for (const item of el.children) {
      if (item.tagName !== 'LI' || skipped(item)) continue;
      const marker = ordered ? `${number++}. ` : '- ';
      const lines = blocks(item).join('\n').split('\n');
      items.push(marker + lines[0] + lines.slice(1).map(line => '\n' + (line ? ' '.repeat(marker.length) + line : '')).join(''));
    }
    return items.join('\n');
  };

  const table = el => {
    const rows = Array.from(el.querySelectorAll('tr')).filter(row => row.closest('table') === el && !skipped(row))
      .map(row => Array.from(row.children).filter(cell => /^T[DH]$/.test(cell.tagName)));
    if (!rows.length) return '';
    const width = Math.max(...rows.map(cells => cells.length));
    const text = cell => cell ? inline(cell).replace(/\s+/g, ' ').trim().replace(/\|/g, '\\|') : '';
    const line = cells => '| ' + Array.from({ length: width }, (_, i) => text(cells[i])).join(' | ') + ' |';
    const align = cell => {
      const side = cell?.getAttribute('data-d-align') || cell?.getAttribute('align') || cell?.style.textAlign || '';
      return /^(end|right)$/.test(side) ? '---:' : side === 'center' ? ':---:' : '---';
    };
    const head = rows[0];
    return [line(head), '| ' + Array.from({ length: width }, (_, i) => align(head[i])).join(' | ') + ' |',
      ...rows.slice(1).map(line)].join('\n');
  };

  // `node`'s content as Markdown blocks.
  const blocks = node => {
    const out = [];
    let run = []; // inline content waiting to become a paragraph
    const flush = () => {
      const text = run.length ? paragraph(inline(run)) : '';
      if (text) out.push(text);
      run = [];
    };
    for (const child of node.childNodes) {
      if (child.nodeType === Node.ELEMENT_NODE && skipped(child)) continue;
      if (isInline(child)) {
        run.push(child);
        continue;
      }
      if (child.nodeType !== Node.ELEMENT_NODE) continue;
      flush();
      const block = convert(child);
      if (block) out.push(block);
    }
    flush();
    return out;
  };

  const convert = el => {
    const tag = el.tagName;
    if (/^H[1-6]$/.test(tag)) {
      const text = inline(el, true).replace(/\s+/g, ' ').trim();
      return text && '#'.repeat(Number(tag[1])) + ' ' + text;
    }
    if (tag === 'P') return paragraph(inline(el));
    if (tag === 'PRE') return fence(el, el.closest(CODE_FRAME));
    if (el.matches(CODE_FRAME)) {
      const pre = el.querySelector('pre');
      return pre ? fence(pre, el) : blocks(el).join('\n\n');
    }
    if (tag === 'UL' || tag === 'OL') return list(el, tag === 'OL');
    if (tag === 'TABLE') return table(el);
    if (tag === 'HR') return '---';
    if (tag === 'BLOCKQUOTE') return blocks(el).join('\n\n').split('\n').map(line => line ? '> ' + line : '>').join('\n');
    if (el.matches('.katex-display')) return `$$\n${tex(el)}\n$$`;
    if (el.matches(ROW)) {
      // A layout row: its parts on one line.
      const parts = Array.from(el.children).filter(part => !skipped(part))
        .map(part => paragraph(inline(part)).replace(/\n/g, ' ')).filter(Boolean);
      return parts.join(' · ');
    }
    return blocks(el).join('\n\n');
  };

  // Markdown for `root` (an answer, or a part of one), or '' when it holds nothing to show.
  globalThis.__chatcodeMarkdown = root => {
    try {
      return root ? blocks(root).join('\n\n').trim() : '';
    } catch {
      return ''; // the caller falls back to the page's text
    }
  };
})();

// Capture visuals independently of Markdown and relay tool parsing. Send only embedded raster images.
// Page URLs, page markup and other parts of the tab are never included in the visual payload.
(() => {
  const selector = 'img, canvas, svg, [data-d-component="card"], [role="progressbar"], progress, [data-d-component="box"][data-d-has-width]';
  const candidates = parts => {
    const found = new Set();
    for (const part of parts) {
      for (const el of part.querySelectorAll(selector)) {
        if (el.closest('nav, pre, [data-markdown-text-tone], [hidden], [data-code-block-controls], [data-message-author-role="user"]')) continue;
        const {width, height} = el.getBoundingClientRect();
        if (!el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) continue;
        if (el.matches('img, canvas, svg')) {
          if (width < 64 || height < 40 || (el.matches('img') && !el.naturalWidth)) continue;
          found.add(el);
        } else {
          const card = el.closest('[data-d-component="card"]');
          if (card && part.contains(card) && !card.querySelector('img,canvas') &&
              card.querySelector('[data-d-has-width], [style*="width:"], progress, [role="progressbar"]')) found.add(card);
          else if (width >= 60 && height >= 3 && el.matches('progress,[role="progressbar"]')) found.add(el);
          else if (!card && height >= 3 && height <= 40 && el.parentElement?.offsetWidth >= 100 &&
                   el.parentElement.offsetHeight <= 64 &&
                   getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)') found.add(el.parentElement);
        }
        if (found.size >= 6) return [...found];
      }
    }
    return [...found];
  };

  // Repaint simple HTML cards (including segmented bars) from their actual layout and computed colours.
  function paintCard(ctx, root, rect) {
    ctx.fillStyle = 'white';
    for (let parent = root; parent; parent = parent.parentElement) {
      const color = getComputedStyle(parent).backgroundColor;
      if (color.startsWith('rgb(')) { ctx.fillStyle = color; break; }
    }
    ctx.fillRect(0, 0, rect.width, rect.height);
    for (const el of [root, ...root.querySelectorAll('*')].slice(0, 300)) {
      if (!el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) || el.closest('button,script,style,[hidden]')) continue;
      const style = getComputedStyle(el), box = el.getBoundingClientRect();
      const x = box.left - rect.left, y = box.top - rect.top;
      ctx.fillStyle = style.backgroundColor;
      ctx.beginPath();
      ctx.roundRect(x, y, box.width, box.height, parseFloat(style.borderRadius) || 0);
      ctx.fill();
      if (el.matches('progress, [role="progressbar"]') && !el.childElementCount) {
        const value = el.matches('progress') ? el.position :
          Number(el.ariaValueNow) / Number(el.ariaValueMax || 100);
        ctx.fillStyle = '#dce4ef';
        ctx.fillRect(x, y, box.width, box.height);
        ctx.fillStyle = '#4285d4';
        ctx.fillRect(x, y, box.width * Math.min(1, Math.max(0, value)), box.height);
      }
      ctx.fillStyle = style.color;
      ctx.font = style.fontWeight + ' ' + style.fontSize + ' ' + style.fontFamily;
      ctx.textBaseline = 'middle';
      for (const child of el.childNodes) {
        if (child.nodeType !== Node.TEXT_NODE || !child.data.trim()) continue;
        const range = document.createRange();
        range.selectNodeContents(child);
        const r = range.getBoundingClientRect();
        ctx.fillText(child.data.trim(), r.left - rect.left, r.top - rect.top + r.height / 2, r.width);
      }
    }
  }

  async function capture(el, preview, limit) {
    const rect = el.getBoundingClientRect();
    const w = el.naturalWidth || (el.matches('canvas') && el.width) || rect.width;
    const h = el.naturalHeight || (el.matches('canvas') && el.height) || rect.height;
    if (!w || !h) return;
    let source = el;
    if (el.matches('svg')) {
      const nodes = [el, ...el.querySelectorAll('*')];
      if (nodes.length > 3000) return;
      const copy = el.cloneNode(true);
      copy.setAttribute('width', rect.width);
      copy.setAttribute('height', rect.height);
      [copy, ...copy.querySelectorAll('*')].forEach((item, i) => {
        const style = getComputedStyle(nodes[i]);
        for (const key of ['fill','stroke','stroke-width','font-size','font-family','color','opacity'])
          item.style.setProperty(key, style.getPropertyValue(key));
      });
      source = new Image();
      source.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(new XMLSerializer().serializeToString(copy));
      await Promise.race([source.decode(), new Promise((_, reject) => {
        setTimeout(() => reject(new Error('SVG decode timed out')), 1000);
      })]);
    }
    if (el.matches('img') && !preview) {
      // Preserve the original raster bytes when available from the page's own origin or a local blob.
      const url = new URL(el.currentSrc || el.src);
      if (url.protocol === 'data:' || (url.origin === location.origin && ['https:', 'blob:'].includes(url.protocol))) {
        try {
          // Use only bytes the browser already has. Don't replay signed requests just to obtain a download.
          const response = await fetch(url, {mode:'same-origin', redirect:'error', signal:AbortSignal.timeout(900),
            cache: url.protocol === 'https:' ? 'only-if-cached' : 'default'});
          const mime = response.headers.get('Content-Type')?.split(';')[0];
          if (response.ok && (url.protocol !== 'https:' || response.headers.has('Content-Length')) &&
              /^image\/(png|jpeg|webp|gif)$/.test(mime) && Number(response.headers.get('Content-Length')) <= limit * .74) {
            const blob = await response.blob();
            if (blob.size <= limit * .74) {
              const reader = new FileReader();
              return await new Promise(resolve => {
                reader.onload = () => resolve(reader.result);
                reader.onerror = () => resolve(null);
                reader.readAsDataURL(blob);
              });
            }
          }
        } catch { /* use the decoded pixels instead */ }
      }
    }
    const canvas = document.createElement('canvas');
    const scale = Math.min(1, (preview ? 640 : 2048) / Math.max(w,h));
    for (const factor of [scale, scale * .55, scale * .25]) {
      canvas.width = Math.max(1, Math.round(w * factor));
      canvas.height = Math.max(1, Math.round(h * factor));
      const ctx = canvas.getContext('2d');
      ctx.scale(factor, factor);
      if (el.matches('img,canvas,svg')) ctx.drawImage(source,0,0,w,h);
      else paintCard(ctx, el, rect);
      const result = canvas.toDataURL('image/webp', preview ? .76 : .94);
      if (result.length <= limit) return result;
    }
  }

  globalThis.__chatcodeVisuals = candidates;
  globalThis.__chatcodeCapture = async (elements, preview = false) => {
    const visuals = [];
    // Leave room for the text and code blocks in the bridge's 8 MiB messages.
    let left = preview ? 400_000 : 4_000_000;
    for (const el of elements) {
      if (left < 4096) break;
      try {
        const src = await capture(el, preview, left);
        if (src && !visuals.includes(src)) { visuals.push(src); left -= src.length; }
      } catch { /* e.g. cross-origin pixels: keep the rest of the answer */ }
    }
    return visuals;
  };
})();
