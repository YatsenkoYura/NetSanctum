/* Vault picture viewer.
 *
 * A classic script loaded before the dashboard's own: it declares globals the
 * dashboard calls (openVaultViewer, openVaultLightbox, closeVaultLightbox) and
 * uses the dashboard's helpers (isVideoCard, vaultPlayerHtml, bindVaultPlayer,
 * safeImageUrl, itemImageUrl, vaultImgTag, bindVaultFileImages, openVaultItemView,
 * statusLabel) only when it runs, never while it loads.
 */

// ── PICTURE VIEWER ───────────────────────────────────────────────────
/* Full-screen viewing for a picture, or for a stack's gallery. A picture zooms by
   wheel or pinch, pans by drag and toggles on double tap; a clip plays in the
   player; arrows or the side buttons walk the gallery; and the card's own text
   sits beside it. It shows the blob the card already decoded, so a sealed
   picture needs no second fetch. */
var vaultViewer = null;

function closeVaultLightbox() {
  if (vaultViewer) vaultViewer.destroy();
}

function openVaultLightbox(source) {
  if (source) openVaultViewer([{ src: source }], 0);
}

function openVaultViewer(entries, start) {
  if (!entries || !entries.length || vaultViewer) return;
  let index = Math.min(Math.max(start || 0, 0), entries.length - 1);
  const withText = entries.some(entry => entry.card);
  const root = document.createElement('div');
  root.id = 'vault-lightbox';
  root.setAttribute('role', 'dialog');
  root.setAttribute('aria-label', 'Просмотр');
  const stage = document.createElement('div');
  stage.className = 'vlb-stage';
  const side = document.createElement('div');
  side.className = 'vlb-side';
  const bar = document.createElement('div');
  bar.className = 'vlb-bar';
  const count = document.createElement('div');
  count.className = 'vlb-count';
  const button = (label, title, handler, className) => {
    const el = document.createElement('button');
    el.type = 'button';
    el.textContent = label;
    el.title = title;
    el.setAttribute('aria-label', title);
    if (className) el.className = className;
    el.addEventListener('click', (event) => { event.stopPropagation(); handler(); });
    el.addEventListener('pointerdown', (event) => event.stopPropagation());
    return el;
  };

  let scale = 1, x = 0, y = 0, base = 1;
  let img = null;
  let player = null;
  let isClip = false;
  const apply = () => { if (img) img.style.transform = `translate(${x}px, ${y}px) scale(${scale})`; };
  const size = () => ({ w: stage.clientWidth, h: stage.clientHeight });
  const fit = () => {
    if (!img) return;
    const { w, h } = size();
    const nw = img.naturalWidth || 1, nh = img.naturalHeight || 1;
    base = Math.min(w / nw, h / nh, 1);
    scale = base;
    x = (w - nw * scale) / 2;
    y = (h - nh * scale) / 2;
    apply();
  };
  const zoomAt = (factor, cx, cy) => {
    if (!img) return;
    const next = Math.min(Math.max(scale * factor, base * 0.5), 12);
    const k = next / scale;
    x = cx - (cx - x) * k;
    y = cy - (cy - y) * k;
    scale = next;
    apply();
  };
  const zoomBy = (factor) => { const { w, h } = size(); zoomAt(factor, w / 2, h / 2); };

  const zoomButtons = [
    button('+', 'Приблизить', () => zoomBy(1.4)),
    button('−', 'Отдалить', () => zoomBy(1 / 1.4)),
    button('1:1', 'Реальный размер', () => { const { w, h } = size(); zoomAt(1 / scale, w / 2, h / 2); }),
    button('⤢', 'Вписать в экран', fit),
  ];
  bar.append(...zoomButtons, button('✕', 'Закрыть', () => viewer.destroy()));
  stage.append(bar);
  if (entries.length > 1) {
    stage.append(
      count,
      button('‹', 'Предыдущая', () => go(-1), 'vlb-nav vlb-prev'),
      button('›', 'Следующая', () => go(1), 'vlb-nav vlb-next'),
    );
  }
  root.append(stage);
  if (withText) root.append(side);

  const clearStage = () => {
    if (player && player.stop) player.stop();
    player = null;
    stage.querySelectorAll('.vlb-img, .vlb-media, .vlb-state').forEach(node => node.remove());
    img = null;
  };

  const showSide = (entry) => {
    side.replaceChildren();
    const card = entry.card;
    if (!card) return;
    const title = String(card.title || card.og_title || '').trim();
    const text = String(card.content || '').trim();
    const head = document.createElement('div');
    head.className = 'vlb-title';
    head.textContent = title || `Карточка #${card.id}`;
    side.append(head);
    const body = document.createElement('div');
    body.className = text ? 'vlb-text' : 'vlb-empty';
    body.textContent = text || 'Текста у этой карточки нет.';
    side.append(body);
    if (card.created_at) {
      const meta = document.createElement('div');
      meta.className = 'vlb-meta';
      meta.textContent = new Date(card.created_at).toLocaleString('ru-RU');
      side.append(meta);
    }
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'vlb-open';
    open.textContent = 'Открыть карточку';
    open.addEventListener('click', () => { viewer.destroy(); openVaultItemView(window._vaultCache[card.id] || card); });
    side.append(open);
  };

  const show = (next) => {
    index = (next + entries.length) % entries.length;
    const entry = entries[index];
    clearStage();
    count.textContent = `${index + 1} / ${entries.length}`;
    const card = entry.card;
    isClip = !!card && isVideoCard(card);
    zoomButtons.forEach(el => { el.style.display = isClip ? 'none' : ''; });
    stage.classList.remove('panning');
    if (isClip) {
      const playable = card.has_media && card.media_status !== 'blind';
      if (playable) {
        const poster = safeImageUrl(card.og_image);
        const posterAttr = poster && !isVaultFileUrl(poster) ? poster : '';
        const wrap = document.createElement('div');
        wrap.className = 'vlb-media';
        wrap.innerHTML = vaultPlayerHtml(card, 'video', posterAttr);
        stage.append(wrap);
        player = bindVaultPlayer(wrap.querySelector('[data-vp-root]'), card, 'video');
      } else {
        const note = document.createElement('div');
        note.className = 'vlb-state';
        note.textContent = card.is_locked ? 'Зашифровано' : statusLabel(card.media_status);
        stage.append(note);
      }
    } else {
      const url = entry.src || (card ? (safeImageUrl(card.og_image) || itemImageUrl(card)) : '');
      if (!url) {
        const note = document.createElement('div');
        note.className = 'vlb-state';
        note.textContent = 'Изображение недоступно';
        stage.append(note);
      } else {
        const holder = document.createElement('div');
        holder.innerHTML = (!entry.src && card) ? vaultImgTag(card, url, 'vlb-img') : '';
        img = holder.firstElementChild || document.createElement('img');
        img.className = 'vlb-img';
        img.alt = '';
        img.draggable = false;
        img.addEventListener('load', fit, { once: true });
        stage.append(img);
        if (entry.src || !card) img.src = url;
        else bindVaultFileImages(stage);
        if (img.complete && img.naturalWidth) fit();
      }
    }
    showSide(entry);
  };

  const go = (step) => { if (entries.length > 1) show(index + step); };

  // Pointers: one pans, two pinch.
  const pointers = new Map();
  let pinch = null, moved = false, downAt = null;
  stage.addEventListener('pointerdown', (event) => {
    if (isClip || event.target.closest('.vlb-bar, .vlb-nav')) return;
    stage.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    moved = false;
    downAt = { x: event.clientX, y: event.clientY, onImage: event.target === img };
    if (pointers.size === 2) {
      const [a, b] = Array.from(pointers.values());
      pinch = { dist: Math.hypot(a.x - b.x, a.y - b.y) || 1 };
    }
    stage.classList.add('panning');
  });
  stage.addEventListener('pointermove', (event) => {
    const last = pointers.get(event.pointerId);
    if (!last) return;
    const now = { x: event.clientX, y: event.clientY };
    pointers.set(event.pointerId, now);
    if (pointers.size === 2 && pinch) {
      const [a, b] = Array.from(pointers.values());
      const dist = Math.hypot(a.x - b.x, a.y - b.y) || 1;
      const box = stage.getBoundingClientRect();
      zoomAt(dist / pinch.dist, (a.x + b.x) / 2 - box.left, (a.y + b.y) / 2 - box.top);
      pinch.dist = dist;
      moved = true;
      return;
    }
    if (pointers.size === 1 && downAt) {
      if (Math.abs(now.x - downAt.x) + Math.abs(now.y - downAt.y) > 6) moved = true;
      x += now.x - last.x;
      y += now.y - last.y;
      apply();
    }
  });
  const release = (event) => {
    pointers.delete(event.pointerId);
    if (pointers.size < 2) pinch = null;
    if (!pointers.size) stage.classList.remove('panning');
  };
  stage.addEventListener('pointerup', (event) => {
    const wasTap = !moved && pointers.size === 1;
    release(event);
    // A bare picture closes on a tap on the dark; a gallery keeps its place.
    if (wasTap && !withText && downAt && !downAt.onImage && !event.target.closest('.vlb-bar, .vlb-nav')) viewer.destroy();
  });
  stage.addEventListener('pointercancel', release);
  stage.addEventListener('wheel', (event) => {
    if (isClip) return;
    event.preventDefault();
    const box = stage.getBoundingClientRect();
    zoomAt(event.deltaY < 0 ? 1.15 : 1 / 1.15, event.clientX - box.left, event.clientY - box.top);
  }, { passive: false });
  stage.addEventListener('dblclick', (event) => {
    if (isClip || event.target.closest('.vlb-bar, .vlb-nav')) return;
    const box = stage.getBoundingClientRect();
    if (scale > base * 1.05) fit(); else zoomAt(2.5 / (scale / base), event.clientX - box.left, event.clientY - box.top);
  });

  const onKey = (event) => {
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); viewer.destroy(); return; }
    if (event.target && event.target.closest && event.target.closest('input, textarea')) return;
    // Arrows walk the gallery here and must not also walk the page's reading order.
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      if (isClip && event.target && event.target.closest && event.target.closest('.vp-seek')) return;
      event.preventDefault(); event.stopPropagation();
      go(event.key === 'ArrowLeft' ? -1 : 1);
    } else if (!isClip && (event.key === '+' || event.key === '=')) zoomBy(1.25);
    else if (!isClip && event.key === '-') zoomBy(0.8);
    else if (!isClip && event.key === '0') fit();
  };

  const viewer = {
    destroy() {
      clearStage();
      root.remove();
      document.removeEventListener('keydown', onKey, true);
      window.removeEventListener('resize', fit);
      vaultViewer = null;
    },
  };
  vaultViewer = viewer;
  document.body.appendChild(root);
  document.addEventListener('keydown', onKey, true);
  window.addEventListener('resize', fit);
  show(index);
}

// The pictures that open: the note's own, a note's media, the media view. Not a
// grid tile (that opens the card) and not a video poster (that plays).
if (!window.__vaultLightboxBound) document.addEventListener('click', (event) => {
  const img = event.target instanceof Element ? event.target.closest('#editor-image-container img, #editor-attachments .na-body img, #media-stage img') : null;
  if (!img || img.closest('[data-vp-root]')) return;
  const source = img.currentSrc || img.src;
  if (!source) return;
  event.preventDefault();
  openVaultLightbox(source);
});
window.__vaultLightboxBound = true;
