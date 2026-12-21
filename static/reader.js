/* PalabraHub Reader — M1 Core Loop (mobile interaction polish)
 * - Pre-seeded Spanish RSS sources (BBC Mundo, DW Español, France24, El País) + custom RSS + URL/text import
 * - Silent background pre-translation on article open (hidden by default; click paragraph = instant reveal)
 * - Conflict-free gesture state machine:
 *     * Short tap on paragraph => toggle Chinese translation
 *     * Long-press (380ms) on word (mobile/desktop) => contextual lookup sheet (meaning + roots + EN cognates)
 *     * Desktop quick shortcuts: double-click word or Alt+click word => instant lookup
 *     * Scroll > 12px (dominant axis) cancels press
 * - One-click add to PalabraHub favorites with original sentence & translation
 *
 * Shared contract with index.html:
 *   window.__PH_API__: pushLayer, markLayerClosed, syncBodyLock, stopWordSpeak (all optional / safe-called)
 *   window.PalabraReader: onEnter, onLeave, handleBack, stopSpeak
 */
(() => {
  'use strict';

  const WORD_RE = /([A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+)/g;
  const LONG_PRESS_MS = 380;
  const PRESS_VISUAL_MS = 60;
  const MOVE_CANCEL_PX = 12;
  const CLICK_SUPPRESS_MS = 420;
  const SHEET_CLOSE_DIST = 80;
  const SHEET_CLOSE_VELOCITY = 0.5; // px/ms
  const PARA_TRANS_TIMEOUT_MS = 25000;
  const BULK_TRANS_CONCURRENCY = 2;
  const SPEAK_IDLE_HTML = '🔊 朗读';
  const SPEAK_ACTIVE_HTML = '⏹ 停止';
  const TIP_HIDDEN_KEY = 'ph_rd_tip_hidden';

  const state = {
    mode: 'list', // 'list' | 'article'
    viewActive: false,
    sources: [],
    articles: [],
    filterSourceId: null, // null=all, 0=manual, >0=source id
    filterStatus: 'all',  // 'all' | 'unread'
    searchQ: '',
    refreshing: false,
    listLoadSeq: 0,
    listScrollY: 0,
    searchTimer: null,

    // Active article
    article: null,
    openParas: new Set(),
    paraErrors: new Map(), // paraIdx -> error message
    paraInflight: new Map(), // paraIdx -> AbortController
    bulk: null, // { active, queue, artId, concurrency }
    showTitleZh: false,
    showAllZh: false,
    favWords: new Set(),
    lookedWords: new Set(),
    fontSize: Number(localStorage.getItem('ph_rd_fs') || '1.16') || 1.16,
    prePollTimer: null,
    prePollKick: null,
    prePollAbort: null,
    prePollBusy: false,
    preStatus: { running: false, translated: 0, total: 0, failed: 0 },
    prePanelOpen: false,
    activeAudio: null,
    activeSpeakBtn: null,
    activeSpeakQueue: null,
    speakGen: 0,
    progressTimer: null,
    lastSavedPara: 0,
    scrollHandler: null,
    resizeHandler: null,
    toolbarRO: null,

    // Gesture suppression: timestamp (ms). A value in the past = inactive.
    suppressClickUntil: 0,

    // Word lookup sheet state
    sheetOpen: false,
    sheetAbort: null,
    lookupSeq: 0,
    selectedWordEl: null,
    lookup: null, // { surface, lemma, sentence, paraIdx, init, context, core, data, isFav, loading, error, ui }
  };

  // Track whether THIS module added body.modal-open in the fallback path (no host syncBodyLock)
  let bodyLockByReader = false;
  // Pending desktop single-click paragraph toggle (cancelled by a double-click lookup)
  let pendingClickToggle = null;
  let lastPrePanelSig = '';

  function cancelPendingClickToggle() {
    if (pendingClickToggle) {
      clearTimeout(pendingClickToggle.timer);
      pendingClickToggle = null;
    }
  }

  function api() {
    return window.__PH_API__ || {};
  }

  function pushLayerSafe(name) {
    const fn = api().pushLayer;
    if (typeof fn === 'function') {
      try { fn(name); } catch (_) {}
    }
  }

  function markLayerClosedSafe(name) {
    const fn = api().markLayerClosed;
    if (typeof fn === 'function') {
      try { fn(name); } catch (_) {}
    }
  }

  function isModalOpen(id) {
    const el = document.getElementById(id);
    return !!el && !el.classList.contains('hidden');
  }

  // Keep background scroll locked while any reader overlay is open.
  // Delegates to host syncBodyLock when available, then guarantees the lock for reader layers.
  function syncBodyLockSafe() {
    const readerOpen = state.sheetOpen || isModalOpen('rdImportModal') || isModalOpen('rdSourcesModal');
    const fn = api().syncBodyLock;
    if (typeof fn === 'function') {
      try { fn(); } catch (_) {}
      if (readerOpen) document.body.classList.add('modal-open');
      bodyLockByReader = readerOpen;
      return;
    }
    if (readerOpen) {
      if (!document.body.classList.contains('modal-open')) {
        bodyLockByReader = true;
        document.body.classList.add('modal-open');
      }
    } else if (bodyLockByReader) {
      bodyLockByReader = false;
      document.body.classList.remove('modal-open');
    }
  }

  function openModal(id) {
    const el = document.getElementById(id);
    if (!el || !el.classList.contains('hidden')) return;
    el.classList.remove('hidden');
    pushLayerSafe('rd-modal');
    syncBodyLockSafe();
  }

  function closeModal(id, opts = {}) {
    const el = document.getElementById(id);
    if (!el || el.classList.contains('hidden')) return;
    el.classList.add('hidden');
    if (opts.user !== false) markLayerClosedSafe('rd-modal');
    syncBodyLockSafe();
  }

  function esc(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function normWord(w) {
    return String(w || '').trim().toLowerCase();
  }

  function safeStorageGet(key) {
    try { return localStorage.getItem(key); } catch (_) { return null; }
  }

  function safeStorageSet(key, val) {
    try { localStorage.setItem(key, val); } catch (_) {}
  }

  function fmtTime(ts) {
    if (!ts) return '';
    const d = new Date(ts * 1000);
    const diffMin = Math.floor((Date.now() - d.getTime()) / 60000);
    if (diffMin < 1) return '刚刚';
    if (diffMin < 60) return `${diffMin}分钟前`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr}小时前`;
    const m = d.getMonth() + 1;
    const day = d.getDate();
    return `${m}/${day}`;
  }

  function rootEl() {
    return document.getElementById('viewRead');
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `请求失败 (${res.status})`);
    return data;
  }

  function toast(msg, opts) {
    if (api().showToast) api().showToast(msg, opts);
  }

  // Instant programmatic scroll even when CSS sets scroll-behavior: smooth
  function scrollToInstant(y) {
    const html = document.documentElement;
    const prev = html.style.scrollBehavior;
    html.style.scrollBehavior = 'auto';
    window.scrollTo({ top: Math.max(0, Number(y) || 0), behavior: 'auto' });
    requestAnimationFrame(() => { html.style.scrollBehavior = prev; });
  }

  // ─────────── Extract sentence containing word ───────────
  function extractContextSentence(paraText, word) {
    const clean = String(paraText || '').trim();
    if (!clean) return '';
    const parts = clean.match(/[^.!?。！？]+[.!?。！？]*/g) || [clean];
    const target = normWord(word);
    for (const s of parts) {
      if (s.toLowerCase().includes(target)) {
        return s.trim().slice(0, 420);
      }
    }
    return clean.slice(0, 320);
  }

  // ─────────── Tokenize paragraph preserving punctuation ───────────
  function renderTokenizedText(text) {
    if (!text) return '';
    const out = [];
    let last = 0;
    WORD_RE.lastIndex = 0;
    let m;
    while ((m = WORD_RE.exec(text)) !== null) {
      if (m.index > last) out.push(esc(text.slice(last, m.index)));
      const w = m[1];
      const nw = normWord(w);
      const cls = ['rd-word'];
      if (w.length >= 2 && state.favWords.has(nw)) cls.push('is-fav');
      if (state.lookedWords.has(nw)) cls.push('is-looked');
      out.push(`<span class="${cls.join(' ')}" data-w="${esc(w)}">${esc(w)}</span>`);
      last = m.index + w.length;
    }
    if (last < text.length) out.push(esc(text.slice(last)));
    return out.join('');
  }

  // ─────────── Ensure persistent sheet & modals exist in DOM ───────────
  function ensureOverlays() {
    if (document.getElementById('rdSheet')) return;
    const html = `
      <div id="rdSheetBackdrop" class="rd-sheet-backdrop" aria-hidden="true"></div>
      <aside id="rdSheet" class="rd-sheet" role="dialog" aria-modal="true" aria-label="单词解析">
        <div id="rdSheetGrab" class="rd-sheet-grab" title="向下拖动关闭" aria-hidden="true"><div class="rd-sheet-handle"></div></div>
        <div id="rdSheetBody" class="rd-sheet-body ph-scroll"></div>
      </aside>

      <div id="rdImportModal" class="rd-modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="rdImpTitle">
        <div class="rd-modal space-y-4">
          <div class="flex items-center justify-between gap-2">
            <h3 id="rdImpTitle" class="text-base font-bold ph-ink">导入西语文章</h3>
            <button type="button" data-rd-close="rdImportModal" class="ph-btn-ghost rd-tap w-10 h-10 rounded-xl flex items-center justify-center" aria-label="关闭">✕</button>
          </div>
          <div class="flex gap-1.5 p-1 rounded-xl ph-segment">
            <button type="button" id="rdImpTabUrl" class="ph-nav-tab is-active flex-1 min-h-[40px] py-1.5 rounded-lg text-xs font-semibold">粘贴链接 (URL)</button>
            <button type="button" id="rdImpTabText" class="ph-nav-tab flex-1 min-h-[40px] py-1.5 rounded-lg text-xs font-semibold">粘贴文本</button>
          </div>
          <div id="rdImpPanelUrl" class="space-y-2.5">
            <label class="block text-xs font-medium ph-ink-2" for="rdImpUrlInput">文章链接（支持 BBC Mundo、DW、France24 及常规新闻页）</label>
            <input id="rdImpUrlInput" type="url" inputmode="url" autocomplete="off" class="rd-input w-full px-3 py-2.5 rounded-xl border ph-input" placeholder="https://www.bbc.com/mundo/articles/...">
          </div>
          <div id="rdImpPanelText" class="hidden space-y-2.5">
            <label class="block text-xs font-medium ph-ink-2" for="rdImpTitleInput">标题（可选）</label>
            <input id="rdImpTitleInput" type="text" class="rd-input w-full px-3 py-2.5 rounded-xl border ph-input" placeholder="例如：Mi artículo de práctica">
            <label class="block text-xs font-medium ph-ink-2" for="rdImpTextInput">西语正文（空行分段）</label>
            <textarea id="rdImpTextInput" rows="7" class="rd-input w-full px-3 py-2.5 rounded-xl border ph-input" placeholder="粘贴任意西班牙语文章正文..."></textarea>
          </div>
          <div id="rdImpErr" class="hidden rd-error-box text-xs px-3 py-2"></div>
          <div class="flex justify-end gap-2 pt-1">
            <button type="button" data-rd-close="rdImportModal" class="ph-btn rd-tap px-4 rounded-xl text-xs font-semibold">取消</button>
            <button type="button" id="rdImpSubmitBtn" class="rd-btn-primary rd-tap px-4 rounded-xl text-xs">导入并开始阅读</button>
          </div>
        </div>
      </div>

      <div id="rdSourcesModal" class="rd-modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="rdSrcTitle">
        <div class="rd-modal space-y-4">
          <div class="flex items-center justify-between gap-2">
            <h3 id="rdSrcTitle" class="text-base font-bold ph-ink">RSS 订阅源管理</h3>
            <button type="button" data-rd-close="rdSourcesModal" class="ph-btn-ghost rd-tap w-10 h-10 rounded-xl flex items-center justify-center" aria-label="关闭">✕</button>
          </div>
          <div id="rdSourcesList" class="space-y-2"></div>
          <div class="pt-3 border-t space-y-2.5" style="border-color:var(--border);">
            <div class="rd-sec-title">添加自定义 RSS / Atom 源</div>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <input id="rdNewSrcName" type="text" class="rd-input px-3 py-2.5 rounded-xl border ph-input" placeholder="名称（如 EFE）" aria-label="订阅源名称">
              <input id="rdNewSrcUrl" type="url" inputmode="url" autocomplete="off" class="rd-input sm:col-span-2 px-3 py-2.5 rounded-xl border ph-input" placeholder="https://.../rss.xml" aria-label="RSS 链接">
            </div>
            <div id="rdSrcErr" class="hidden rd-error-box text-xs px-3 py-2"></div>
            <div class="flex justify-end">
              <button type="button" id="rdAddSrcBtn" class="rd-btn-primary rd-tap px-4 rounded-xl text-xs">校验并添加</button>
            </div>
          </div>
        </div>
      </div>
    `;
    const wrap = document.createElement('div');
    wrap.innerHTML = html;
    document.body.appendChild(wrap);
    bindOverlayEvents();
    bindSheetDrag();
  }

  function bindOverlayEvents() {
    document.getElementById('rdSheetBackdrop').addEventListener('click', () => closeSheet({ user: true }));

    // Any [data-rd-close] button closes its modal as a user action
    document.addEventListener('click', (e) => {
      const closeBtn = e.target.closest('[data-rd-close]');
      if (closeBtn) {
        closeModal(closeBtn.dataset.rdClose);
      }
    });

    // Tap on modal backdrop closes it
    ['rdImportModal', 'rdSourcesModal'].forEach((id) => {
      const el = document.getElementById(id);
      el?.addEventListener('click', (e) => {
        if (e.target === el) closeModal(id);
      });
    });

    // Import modal tabs
    let importMode = 'url';
    const tabUrl = document.getElementById('rdImpTabUrl');
    const tabText = document.getElementById('rdImpTabText');
    const pUrl = document.getElementById('rdImpPanelUrl');
    const pText = document.getElementById('rdImpPanelText');
    tabUrl.addEventListener('click', () => {
      importMode = 'url';
      tabUrl.classList.add('is-active'); tabText.classList.remove('is-active');
      pUrl.classList.remove('hidden'); pText.classList.add('hidden');
    });
    tabText.addEventListener('click', () => {
      importMode = 'text';
      tabText.classList.add('is-active'); tabUrl.classList.remove('is-active');
      pText.classList.remove('hidden'); pUrl.classList.add('hidden');
    });

    document.getElementById('rdImpSubmitBtn').addEventListener('click', async () => {
      const btn = document.getElementById('rdImpSubmitBtn');
      const errBox = document.getElementById('rdImpErr');
      errBox.classList.add('hidden');
      const payload = importMode === 'url'
        ? { mode: 'url', url: document.getElementById('rdImpUrlInput').value.trim() }
        : {
            mode: 'text',
            title: document.getElementById('rdImpTitleInput').value.trim(),
            text: document.getElementById('rdImpTextInput').value,
          };
      btn.disabled = true;
      btn.textContent = '正在导入...';
      try {
        const res = await apiJson('/api/articles/import', { method: 'POST', body: JSON.stringify(payload) });
        closeModal('rdImportModal');
        document.getElementById('rdImpUrlInput').value = '';
        document.getElementById('rdImpTitleInput').value = '';
        document.getElementById('rdImpTextInput').value = '';
        toast(res.fetch_mode === 'summary_only' ? '已导入（仅抓取到摘要）' : `已导入《${String(res.title || '').slice(0, 22)}》`);
        await openArticle(res.article_id);
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        btn.textContent = '导入并开始阅读';
      }
    });

    // Add RSS source
    document.getElementById('rdAddSrcBtn').addEventListener('click', async () => {
      const name = document.getElementById('rdNewSrcName').value.trim();
      const url = document.getElementById('rdNewSrcUrl').value.trim();
      const err = document.getElementById('rdSrcErr');
      err.classList.add('hidden');
      if (!url) { err.textContent = '请输入 RSS 链接'; err.classList.remove('hidden'); return; }
      const btn = document.getElementById('rdAddSrcBtn');
      btn.disabled = true;
      btn.textContent = '校验中...';
      try {
        const res = await apiJson('/api/rss/sources', {
          method: 'POST',
          body: JSON.stringify({ name: name || '自定义源', url }),
        });
        document.getElementById('rdNewSrcName').value = '';
        document.getElementById('rdNewSrcUrl').value = '';
        toast(`已添加 ${res.source.name}（检测到 ${res.preview_count} 篇）`);
        await loadSources();
        renderSourcesModalList();
        if (state.mode === 'list') { refreshChips(); refreshCards(); }
      } catch (e) {
        err.textContent = e.message;
        err.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        btn.textContent = '校验并添加';
      }
    });

    // Esc closes the top-most reader overlay (never navigates away)
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      if (state.sheetOpen) { closeSheet({ user: true }); return; }
      if (isModalOpen('rdImportModal')) { closeModal('rdImportModal'); return; }
      if (isModalOpen('rdSourcesModal')) { closeModal('rdSourcesModal'); return; }
    });
  }

  // ─────────── Sheet drag-to-dismiss (grab handle + pull-down from scrolled-top body) ───────────
  function bindSheetDrag() {
    const sheet = document.getElementById('rdSheet');
    const grab = document.getElementById('rdSheetGrab');
    const body = document.getElementById('rdSheetBody');
    if (!sheet || !grab || !body) return;
    const isDesktop = () => window.matchMedia('(min-width: 960px)').matches;

    const finish = (dist, velocity) => {
      sheet.classList.remove('is-dragging');
      sheet.style.transform = '';
      if (dist > SHEET_CLOSE_DIST || (velocity > SHEET_CLOSE_VELOCITY && dist > 24)) {
        closeSheet({ user: true });
      }
    };

    // 1) Grab handle: pointer events (mouse / touch / pen)
    let gActive = false;
    let gPid = null;
    let gStartY = 0;
    let gLastY = 0;
    let gLastT = 0;
    let gDy = 0;
    let gVel = 0;

    grab.addEventListener('pointerdown', (e) => {
      if (isDesktop() || !state.sheetOpen) return;
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      gActive = true;
      gPid = e.pointerId;
      gStartY = e.clientY;
      gLastY = e.clientY;
      gLastT = performance.now();
      gDy = 0;
      gVel = 0;
      sheet.classList.add('is-dragging');
      try { grab.setPointerCapture(e.pointerId); } catch (_) {}
    });
    grab.addEventListener('pointermove', (e) => {
      if (!gActive || e.pointerId !== gPid) return;
      const now = performance.now();
      const y = e.clientY;
      const dt = now - gLastT;
      if (dt > 0) { gVel = (y - gLastY) / dt; gLastY = y; gLastT = now; }
      gDy = Math.max(0, y - gStartY);
      sheet.style.transform = `translateY(${gDy}px)`;
    });
    const endGrab = (e) => {
      if (!gActive) return;
      if (e && e.pointerId !== undefined && e.pointerId !== gPid) return;
      gActive = false;
      try { grab.releasePointerCapture(gPid); } catch (_) {}
      finish(gDy, gVel);
    };
    grab.addEventListener('pointerup', endGrab);
    grab.addEventListener('pointercancel', endGrab);

    // 2) Pull-down from sheet body when it is scrolled to the very top (touch only)
    let bTouchId = null;
    let bStartY = 0;
    let bLastY = 0;
    let bLastT = 0;
    let bDy = 0;
    let bVel = 0;
    let bArmed = false;
    let bDragging = false;

    body.addEventListener('touchstart', (e) => {
      if (isDesktop() || !state.sheetOpen || e.touches.length !== 1 || gActive) { bArmed = false; return; }
      const t = e.touches[0];
      bTouchId = t.identifier;
      bStartY = t.clientY;
      bLastY = bStartY;
      bLastT = performance.now();
      bDy = 0;
      bVel = 0;
      bDragging = false;
      bArmed = body.scrollTop <= 0;
    }, { passive: true });

    body.addEventListener('touchmove', (e) => {
      if (!bArmed || isDesktop() || e.touches.length !== 1) return;
      const t = e.touches[0];
      if (bTouchId !== null && t.identifier !== bTouchId) return;
      const y = t.clientY;
      const d = y - bStartY;
      if (!bDragging) {
        if (body.scrollTop > 0) { bArmed = false; return; }
        if (d <= 0) { if (d < -2) bArmed = false; return; }
        if (d < 10) return;
        bDragging = true;
        sheet.classList.add('is-dragging');
      }
      if (e.cancelable) e.preventDefault();
      const now = performance.now();
      const dt = now - bLastT;
      if (dt > 0) { bVel = (y - bLastY) / dt; bLastY = y; bLastT = now; }
      bDy = Math.max(0, d);
      sheet.style.transform = `translateY(${bDy}px)`;
    }, { passive: false });

    const endBodyTouch = () => {
      if (!bDragging) { bArmed = false; bTouchId = null; return; }
      bDragging = false;
      bArmed = false;
      bTouchId = null;
      finish(bDy, bVel);
    };
    body.addEventListener('touchend', endBodyTouch);
    body.addEventListener('touchcancel', endBodyTouch);
  }

  // ─────────── Data loading ───────────
  async function loadSources() {
    const data = await apiJson('/api/rss/sources');
    state.sources = data.sources || [];
  }

  async function loadArticles() {
    const seq = ++state.listLoadSeq;
    const p = new URLSearchParams();
    if (state.filterSourceId !== null) p.set('source_id', String(state.filterSourceId));
    if (state.filterStatus !== 'all') p.set('status', state.filterStatus);
    if (state.searchQ.trim()) p.set('q', state.searchQ.trim());
    p.set('limit', '50');
    const data = await apiJson(`/api/articles?${p.toString()}`);
    if (seq !== state.listLoadSeq) return false;
    state.articles = data.items || [];
    return true;
  }

  async function refreshAllSources() {
    if (state.refreshing) return;
    state.refreshing = true;
    setRefreshBtnUi();
    try {
      const res = await apiJson('/api/rss/refresh?limit_per_source=5', { method: 'POST' });
      const added = res.total_added || 0;
      const errs = (res.results || []).filter(r => r.status === 'error');
      if (errs.length) {
        toast(`新增 ${added} 篇（${errs.map(e => e.name).join('、')} 抓取异常）`);
      } else {
        toast(added > 0 ? `已拉取 ${added} 篇新文章` : '已是最新，暂无新文章');
      }
      await Promise.all([loadSources(), loadArticles()]);
    } catch (e) {
      toast(`刷新失败：${e.message}`);
    } finally {
      state.refreshing = false;
      setRefreshBtnUi();
      if (state.mode === 'list') {
        refreshChips();
        refreshCards();
      }
    }
  }

  // ─────────── Sources modal list ───────────
  function renderSourcesModalList() {
    const box = document.getElementById('rdSourcesList');
    if (!box) return;
    box.innerHTML = state.sources.map(s => `
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 p-2.5 rounded-xl border" style="border-color:var(--border);background:var(--bg);">
        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="text-xs font-bold ph-ink truncate">${esc(s.name)}</span>
            <span class="text-[10px] px-1.5 py-0.5 rounded-full ph-ink-3" style="background:var(--surface);border:1px solid var(--border);">${esc(s.category)}</span>
            ${s.last_status === 'error' ? `<span class="text-[10px] rd-text-danger font-semibold" title="${esc(s.last_error)}">异常</span>` : ''}
          </div>
          <div class="text-[11px] font-mono ph-ink-3 truncate mt-0.5">${esc(s.url)}</div>
          <div class="text-[10px] ph-ink-3 mt-0.5">已导入 ${s.article_count || 0} 篇${s.last_fetched_at ? ` · 上次 ${fmtTime(s.last_fetched_at)}` : ''}</div>
        </div>
        <div class="flex items-center gap-1.5 flex-shrink-0 self-end sm:self-auto">
          <button type="button" data-rd-fetch-src="${s.id}" class="ph-btn rd-tap px-2.5 rounded-lg text-[11px] font-semibold">拉取</button>
          <button type="button" data-rd-toggle-src="${s.id}" data-enabled="${s.enabled ? 1 : 0}" class="rd-tap px-2.5 rounded-lg text-[11px] font-semibold border cursor-pointer" style="${s.enabled ? 'background:var(--accent-soft);border-color:var(--accent-border);color:var(--accent);' : 'background:var(--surface);border-color:var(--border);color:var(--ink-3);'}">${s.enabled ? '已启用' : '已停用'}</button>
          <button type="button" data-rd-del-src="${s.id}" class="ph-btn-ghost rd-tap rounded-lg text-xs" title="删除源" aria-label="删除订阅源 ${esc(s.name)}">✕</button>
        </div>
      </div>
    `).join('');

    box.querySelectorAll('[data-rd-toggle-src]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const id = Number(btn.dataset.rdToggleSrc);
        const en = btn.dataset.enabled !== '1';
        try {
          await apiJson(`/api/rss/sources/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled: en }) });
          await loadSources();
          renderSourcesModalList();
          if (state.mode === 'list') { refreshChips(); refreshCards(); }
        } catch (e) {
          toast(`操作失败：${e.message}`);
        }
      });
    });
    box.querySelectorAll('[data-rd-fetch-src]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const id = Number(btn.dataset.rdFetchSrc);
        btn.disabled = true; btn.textContent = '...';
        try {
          const r = await apiJson(`/api/rss/sources/${id}/fetch?limit=6`, { method: 'POST' });
          toast(r.status === 'ok' ? `${r.name}：新增 ${r.added} 篇` : `${r.name} 失败：${r.error}`);
          await Promise.all([loadSources(), loadArticles()]);
          renderSourcesModalList();
          if (state.mode === 'list') { refreshChips(); refreshCards(); }
        } catch (e) {
          toast(`拉取失败：${e.message}`);
        } finally {
          btn.disabled = false; btn.textContent = '拉取';
        }
      });
    });
    box.querySelectorAll('[data-rd-del-src]').forEach(btn => {
      btn.addEventListener('click', async () => {
        if (!confirm('删除该订阅源？（已导入的文章会保留）')) return;
        const id = Number(btn.dataset.rdDelSrc);
        try {
          await apiJson(`/api/rss/sources/${id}`, { method: 'DELETE' });
          await loadSources();
          renderSourcesModalList();
          if (state.mode === 'list') { refreshChips(); refreshCards(); }
        } catch (e) {
          toast(`删除失败：${e.message}`);
        }
      });
    });
  }

  // ─────────── Render List View (partial refresh keeps search input focused) ───────────
  function buildChipsHtml() {
    return [
      `<button type="button" data-rd-src="" class="rd-chip ${state.filterSourceId === null && state.filterStatus === 'all' ? 'is-active' : ''}">全部</button>`,
      `<button type="button" data-rd-status="unread" class="rd-chip ${state.filterStatus === 'unread' ? 'is-active' : ''}">未读</button>`,
      `<button type="button" data-rd-status="read" class="rd-chip ${state.filterStatus === 'read' ? 'is-active' : ''}">已读</button>`,
      ...state.sources.filter(s => s.enabled || (s.article_count > 0)).map(s =>
        `<button type="button" data-rd-src="${s.id}" class="rd-chip ${state.filterSourceId === s.id ? 'is-active' : ''}">${esc(s.name)}${s.unread_count ? `<span class="opacity-60 font-mono">${s.unread_count}</span>` : ''}</button>`
      ),
      `<button type="button" data-rd-src="0" class="rd-chip ${state.filterSourceId === 0 ? 'is-active' : ''}">手动导入</button>`,
    ].join('');
  }

  function buildCardsHtml() {
    if (!state.articles.length) {
      return `
        <div class="text-center py-14 px-6 rounded-2xl border space-y-3" style="background:var(--surface);border-color:var(--border);">
          <div class="text-lg font-serif font-semibold ph-ink">还没有文章</div>
          <p class="text-xs ph-ink-3 max-w-sm mx-auto">点击右上角「刷新订阅」从 BBC Mundo / DW / France24 拉取最新西语新闻，或手动粘贴文章链接与正文。</p>
          <div class="flex justify-center flex-wrap gap-2 pt-2">
            <button type="button" id="rdEmptyRefresh" class="rd-btn-primary rd-tap px-4 rounded-xl text-xs">刷新订阅</button>
            <button type="button" id="rdEmptyImport" class="ph-btn rd-tap px-4 rounded-xl text-xs font-semibold">导入文章</button>
          </div>
        </div>
      `;
    }
    return state.articles.map(a => {
      const mins = Math.max(1, Math.round((a.word_count || 0) / 160));
      const allTrans = a.para_count > 0 && a.translated_count >= a.para_count;
      const pct = a.para_count > 0 ? Math.min(100, Math.round(((a.read_progress_para || 0) / a.para_count) * 100)) : 0;
      const thumbHtml = a.cover_image_url
        ? `<img class="rd-card-thumb" src="/api/articles/${a.id}/cover" loading="lazy" decoding="async" alt="" onerror="this.style.display='none'">`
        : '';
      return `
        <article class="rd-card ${a.is_read ? 'is-read' : ''}" data-rd-open="${a.id}">
          <div class="flex items-center justify-between gap-2 text-[11px] ph-ink-3 mb-1.5">
            <div class="flex items-center gap-2 min-w-0 flex-wrap">
              <span class="font-semibold px-2 py-0.5 rounded-full" style="background:var(--accent-soft);color:var(--accent);">${esc(a.source_name)}</span>
              <span>${fmtTime(a.published_at || a.created_at)}</span>
              <span>· ${a.word_count || 0} 词 · 约 ${mins} 分钟</span>
              ${a.fetch_mode === 'summary_only' ? '<span class="rd-text-ochre text-[10px] font-semibold">仅摘要</span>' : ''}
              ${a.is_read ? '<span class="text-[10px] font-semibold ph-ink-3">已读</span>' : (pct > 5 ? `<span class="text-[10px] font-mono ph-accent-text">读至 ${pct}%</span>` : '')}
            </div>
            <div class="flex items-center gap-1 flex-shrink-0">
              ${allTrans ? '<span class="rd-badge-olive">已预译</span>' : (a.translated_count > 0 ? `<span class="text-[10px] font-mono ph-ink-3">${a.translated_count}/${a.para_count}</span>` : '')}
              ${a.lookup_count > 0 ? `<span class="text-[10px] font-mono ph-accent-text">查${a.lookup_count}</span>` : ''}
              <button type="button" data-rd-del-art="${a.id}" class="ph-btn-ghost rd-tap rounded-lg text-xs" title="删除文章" aria-label="删除文章">✕</button>
            </div>
          </div>
          <div class="rd-card-row">
            <div class="min-w-0 flex-1">
              <h3 class="rd-card-title">${esc(a.title)}</h3>
              ${a.title_zh ? `<div class="rd-card-title-zh mt-1">${esc(a.title_zh)}</div>` : ''}
              ${a.summary ? `<p class="rd-card-summary mt-1.5">${esc(a.summary)}</p>` : ''}
            </div>
            ${thumbHtml}
          </div>
        </article>
      `;
    }).join('');
  }

  function refreshChips() {
    const el = document.getElementById('rdChips');
    if (el) el.innerHTML = buildChipsHtml();
  }

  function refreshCards() {
    const el = document.getElementById('rdCardList');
    if (!el) return;
    el.innerHTML = buildCardsHtml();
    // Empty-state buttons live inside the refreshed card list
    document.getElementById('rdEmptyRefresh')?.addEventListener('click', refreshAllSources);
    document.getElementById('rdEmptyImport')?.addEventListener('click', openImportModal);
  }

  function setRefreshBtnUi() {
    const btn = document.getElementById('rdRefreshBtn');
    if (!btn) return;
    btn.disabled = !!state.refreshing;
    const icon = document.getElementById('rdRefreshIcon');
    const label = document.getElementById('rdRefreshLabel');
    if (icon) {
      icon.classList.toggle('animate-spin', !!state.refreshing);
      icon.classList.toggle('inline-block', !!state.refreshing);
    }
    if (label) label.textContent = state.refreshing ? '拉取中...' : '刷新订阅';
  }

  function openImportModal() {
    const err = document.getElementById('rdImpErr');
    if (err) err.classList.add('hidden');
    openModal('rdImportModal');
  }

  function renderListView() {
    const root = rootEl();
    if (!root) return;
    clearTimeout(state.searchTimer);
    root.innerHTML = `
      <div class="rd-shell space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 class="font-serif text-2xl font-semibold ph-ink tracking-tight">阅读识词</h1>
            <p class="text-xs ph-ink-3 mt-0.5">打开文章后台静默预译 · 单击段落即看中文 · 长按单词查词根与英语同源词</p>
          </div>
          <div class="flex items-center gap-2 flex-wrap">
            <button type="button" id="rdSourcesBtn" class="ph-btn rd-tap px-3 rounded-xl text-xs font-semibold">订阅源</button>
            <button type="button" id="rdImportBtn" class="ph-btn rd-tap px-3 rounded-xl text-xs font-semibold">+ 导入</button>
            <button type="button" id="rdRefreshBtn" class="rd-btn-primary rd-tap px-3.5 rounded-xl text-xs inline-flex items-center gap-1.5" ${state.refreshing ? 'disabled' : ''}>
              <span id="rdRefreshIcon" class="${state.refreshing ? 'animate-spin inline-block' : ''}">↻</span>
              <span id="rdRefreshLabel">${state.refreshing ? '拉取中...' : '刷新订阅'}</span>
            </button>
          </div>
        </div>

        <div class="flex flex-col sm:flex-row sm:items-center gap-2">
          <div id="rdChips" class="rd-chips-scroll ph-no-scrollbar flex items-center gap-1.5 overflow-x-auto pb-1 flex-1" aria-label="筛选文章">${buildChipsHtml()}</div>
          <input id="rdSearchInput" type="search" enterkeyhint="search" value="${esc(state.searchQ)}" class="rd-input px-3 py-1.5 rounded-xl border text-xs ph-input sm:w-48 min-h-[44px] sm:min-h-[38px]" aria-label="搜索文章标题" placeholder="搜索文章标题...">
        </div>
        <div id="rdCardList" class="space-y-3">${buildCardsHtml()}</div>
      </div>
    `;

    document.getElementById('rdRefreshBtn')?.addEventListener('click', refreshAllSources);
    document.getElementById('rdEmptyRefresh')?.addEventListener('click', refreshAllSources);
    document.getElementById('rdImportBtn')?.addEventListener('click', openImportModal);
    document.getElementById('rdEmptyImport')?.addEventListener('click', openImportModal);
    document.getElementById('rdSourcesBtn')?.addEventListener('click', async () => {
      try { await loadSources(); } catch (e) { toast(`加载订阅源失败：${e.message}`); }
      renderSourcesModalList();
      openModal('rdSourcesModal');
    });

    // Filter chips (delegated on the persistent chips container)
    document.getElementById('rdChips')?.addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-rd-src], button[data-rd-status]');
      if (!btn) return;
      if (btn.dataset.rdSrc !== undefined) {
        state.filterStatus = 'all';
        state.filterSourceId = btn.dataset.rdSrc === '' ? null : Number(btn.dataset.rdSrc);
      } else if (btn.dataset.rdStatus) {
        state.filterSourceId = null;
        const target = btn.dataset.rdStatus;
        state.filterStatus = state.filterStatus === target ? 'all' : target;
      }
      refreshChips();
      try {
        await loadArticles();
        if (state.mode !== 'list') return;
        refreshCards();
      } catch (err) {
        toast(`加载文章失败：${err.message}`);
      }
    });

    // Cards (delegated on the persistent list container)
    document.getElementById('rdCardList')?.addEventListener('click', async (e) => {
      const del = e.target.closest('[data-rd-del-art]');
      if (del) {
        e.stopPropagation();
        if (!confirm('确认删除这篇文章及其翻译缓存？')) return;
        try {
          await apiJson(`/api/articles/${del.dataset.rdDelArt}`, { method: 'DELETE' });
          await Promise.all([loadSources(), loadArticles()]);
          if (state.mode !== 'list') return;
          refreshChips();
          refreshCards();
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
        return;
      }
      const card = e.target.closest('[data-rd-open]');
      if (card) openArticle(Number(card.dataset.rdOpen));
    });

    // Search: debounce only refreshes #rdCardList so the input keeps focus & the mobile keyboard stays open
    document.getElementById('rdSearchInput')?.addEventListener('input', (e) => {
      clearTimeout(state.searchTimer);
      state.searchQ = e.target.value;
      state.searchTimer = setTimeout(async () => {
        try {
          await loadArticles();
          if (state.mode !== 'list') return;
          refreshCards();
        } catch (err) {
          toast(`搜索失败：${err.message}`);
        }
      }, 280);
    });
  }

  // ─────────── Pre-translation polling & status pill ───────────
  function stopPrePoll() {
    if (state.prePollTimer) {
      clearInterval(state.prePollTimer);
      state.prePollTimer = null;
    }
    if (state.prePollKick) {
      clearTimeout(state.prePollKick);
      state.prePollKick = null;
    }
    if (state.prePollAbort) {
      const c = state.prePollAbort;
      state.prePollAbort = null;
      try { c.abort(); } catch (_) {}
    }
    state.prePollBusy = false;
  }

  async function syncPreOnce(articleId, signal) {
    const [st, status] = await Promise.all([
      apiJson(`/api/articles/${articleId}/translations`, { signal }),
      apiJson(`/api/articles/${articleId}/pretranslate/status`, { signal }).catch(() => null),
    ]);
    if (signal && signal.aborted) return null;
    // Strict re-validation after await: never bleed state across articles / views
    if (!state.article || state.article.id !== articleId || state.mode !== 'article') return null;
    if (st.title_zh) state.article.title_zh = st.title_zh;
    const tmap = st.translations || {};
    for (const p of state.article.paragraphs || []) {
      const z = tmap[String(p.para_idx)];
      if (z && !p.translation_zh && isTranslatablePara(p)) {
        p.translation_zh = z;
        state.paraErrors.delete(p.para_idx);
        if (isParaShown(p.para_idx)) {
          applyParaSlot(p.para_idx, paraZhHtml(p));
        }
      }
    }
    state.article.translated_count = st.translated;
    state.article.translatable_count = st.total;
    const merged = {
      running: status ? !!status.running : !!st.running,
      translated: Number(st.translated || 0),
      total: Number(st.total || 0),
      failed: status ? Number(status.failed || 0) : Number((state.preStatus && state.preStatus.failed) || 0),
    };
    updatePrePill(merged);
    return merged;
  }

  async function pollPreNow(articleId) {
    if (!state.article || state.article.id !== articleId || state.mode !== 'article') return;
    try {
      await syncPreOnce(articleId);
    } catch (_) { /* manual refresh is best-effort */ }
  }

  function startPrePoll(articleId) {
    stopPrePoll();
    const tick = async () => {
      if (!state.article || state.article.id !== articleId || state.mode !== 'article') {
        stopPrePoll();
        return;
      }
      if (state.prePollBusy) return;
      state.prePollBusy = true;
      const ctrl = new AbortController();
      state.prePollAbort = ctrl;
      try {
        const merged = await syncPreOnce(articleId, ctrl.signal);
        if (!merged) return;
        if (!merged.running) stopPrePoll();
      } catch (err) {
        if (err && err.name === 'AbortError') return;
        stopPrePoll();
      } finally {
        if (state.prePollAbort === ctrl) {
          state.prePollAbort = null;
          state.prePollBusy = false;
        }
      }
    };
    state.prePollTimer = setInterval(tick, 2400);
    state.prePollKick = setTimeout(tick, 900);
  }

  function prePillView(st) {
    const total = Number(st.total || 0);
    const translated = Number(st.translated || 0);
    const failed = Number(st.failed || 0);
    const running = !!st.running;
    if (total <= 0) return { cls: 'is-hidden', html: '' };
    // Phones show a compact pill (count only) so all toolbar buttons fit on one row.
    const wrap = (full, short) => `<span class="rd-pill-full">${full}</span><span class="rd-pill-short">${short}</span>`;
    if (failed > 0) {
      return {
        cls: 'is-warn',
        html: `${running ? '<span class="rd-dot-pulse"></span>' : ''}${wrap(`已译 ${translated}/${total} · ${failed} 失败`, `${translated}/${total} · ${failed}✕`)}<span class="rd-pre-caret">▾</span>`,
      };
    }
    if (translated >= total) {
      return { cls: 'is-done', html: `✓ ${wrap(`译文就绪 ${translated}/${total}`, `${translated}/${total}`)}<span class="rd-pre-caret">▾</span>` };
    }
    if (running) {
      return { cls: '', html: `<span class="rd-dot-pulse"></span>${wrap(`预译 ${translated}/${total}`, `${translated}/${total}`)}<span class="rd-pre-caret">▾</span>` };
    }
    return { cls: '', html: `${wrap(`已译 ${translated}/${total}`, `${translated}/${total}`)}<span class="rd-pre-caret">▾</span>` };
  }

  function updatePrePill(st) {
    if (!st) return;
    state.preStatus = {
      running: !!st.running,
      translated: Number(st.translated || 0),
      total: Number(st.total || 0),
      failed: Number(st.failed || 0),
    };
    const el = document.getElementById('rdPrePill');
    if (el) {
      const v = prePillView(state.preStatus);
      el.className = `rd-pre-pill ${v.cls}`;
      el.innerHTML = v.html;
    }
    renderPrePanel();
  }

  function renderPrePanel() {
    const panel = document.getElementById('rdPrePanel');
    const pill = document.getElementById('rdPrePill');
    if (!panel) return;
    const st = state.preStatus || { running: false, translated: 0, total: 0, failed: 0 };
    const show = state.prePanelOpen && st.total > 0;
    panel.classList.toggle('hidden', !show);
    if (pill) pill.setAttribute('aria-expanded', show ? 'true' : 'false');
    if (!show) { lastPrePanelSig = ''; panel.innerHTML = ''; return; }
    const done = st.total > 0 && st.translated >= st.total && !st.failed;
    const stateLabel = st.running ? '后台预译进行中…' : (done ? '翻译已全部就绪' : (st.failed > 0 ? '已完成，但有失败段' : '预译未运行'));
    const sig = `${st.running}|${st.translated}|${st.total}|${st.failed}`;
    if (sig === lastPrePanelSig && panel.innerHTML) return; // avoid DOM churn on every poll tick
    lastPrePanelSig = sig;
    panel.innerHTML = `
      <div class="rd-pre-panel-row">
        <span><strong class="ph-ink">后台预译</strong> · 已译 ${st.translated}/${st.total}${st.failed > 0 ? ` · <span class="rd-text-ochre">失败 ${st.failed}</span>` : ''}</span>
        <span class="rd-pre-panel-meta">${stateLabel}</span>
      </div>
      ${st.failed > 0 && !st.running ? '<div class="rd-pre-panel-meta mt-1">失败段落可在正文中展开后点击「点击重试」，或重新触发后台预译。</div>' : ''}
      <div class="rd-pre-panel-actions">
        ${st.running
          ? '<button type="button" class="ph-btn rd-tap px-3 rounded-lg text-xs font-semibold" data-rd-pre-action="stop">暂停预译</button>'
          : (done ? '' : '<button type="button" class="rd-btn-primary rd-tap px-3 rounded-lg text-xs" data-rd-pre-action="restart">重新触发预译</button>')}
        <button type="button" class="ph-btn rd-tap px-3 rounded-lg text-xs font-semibold" data-rd-pre-action="refresh">刷新进度</button>
      </div>
    `;
  }

  // ─────────── Open & Render Article View ───────────
  function isTranslatablePara(p) {
    if (!p) return false;
    const bt = p.block_type || 'p';
    return (bt === 'p' || bt === 'h2' || bt === 'quote') && String(p.content_es || '').trim().length > 0;
  }

  function findPara(art, idx) {
    return ((art && art.paragraphs) || []).find(p => p.para_idx === idx) || null;
  }

  function isParaShown(paraIdx) {
    return state.showAllZh || state.openParas.has(paraIdx);
  }

  function paraErrorBoxHtml(paraIdx, msg) {
    return `<div class="rd-para-zh is-error" lang="zh-CN"><span>翻译失败：${esc(msg)}</span><button type="button" class="rd-retry-btn" data-para-retry="${paraIdx}">点击重试</button></div>`;
  }

  function paraZhHtml(p) {
    if (p && p.translation_zh) return `<div class="rd-para-zh" lang="zh-CN">${esc(p.translation_zh)}</div>`;
    return `<div class="rd-para-zh is-loading" lang="zh-CN"><span class="rd-shimmer"></span></div>`;
  }

  function applyParaSlot(paraIdx, html) {
    const root = rootEl();
    if (!root) return;
    const paraEl = root.querySelector(`.rd-para[data-para-idx="${paraIdx}"]`);
    if (!paraEl) return;
    const slot = paraEl.querySelector('.rd-para-zh-slot');
    if (slot) slot.innerHTML = html || '';
  }

  function abortAllParaTranslations() {
    for (const ctrl of state.paraInflight.values()) {
      try { ctrl.abort(); } catch (_) {}
    }
    state.paraInflight.clear();
    state.bulk = null;
  }

  function startBulkTranslate(artId, indices, concurrency = BULK_TRANS_CONCURRENCY) {
    state.bulk = null;
    if (!indices || !indices.length) return;
    const job = { active: 0, queue: indices.slice(), artId, concurrency: Math.max(1, concurrency) };
    state.bulk = job;
    const pump = () => {
      if (state.bulk !== job) return;
      if (!state.article || state.article.id !== artId || state.mode !== 'article' || !state.showAllZh) return;
      while (job.active < job.concurrency && job.queue.length) {
        const idx = job.queue.shift();
        const p = findPara(state.article, idx);
        if (!p || p.translation_zh || state.paraErrors.has(idx) || state.paraInflight.has(idx)) continue;
        job.active += 1;
        fetchParagraphTranslation(idx).finally(() => {
          job.active = Math.max(0, job.active - 1);
          if (state.bulk === job) pump();
        });
      }
    };
    pump();
  }

  function queueMissingTranslations() {
    const art = state.article;
    if (!art || !state.showAllZh) return;
    const missing = (art.paragraphs || [])
      .filter(p => isTranslatablePara(p) && !p.translation_zh && !state.paraInflight.has(p.para_idx) && !state.paraErrors.has(p.para_idx))
      .map(p => p.para_idx);
    if (missing.length) startBulkTranslate(art.id, missing, BULK_TRANS_CONCURRENCY);
  }

  function initPreStatusFromArticle(art) {
    const pre = art.pretranslate || {};
    state.preStatus = {
      running: !!pre.running,
      translated: Number(pre.translated != null ? pre.translated : (art.translated_count || 0)),
      total: Number(pre.total != null ? pre.total : (art.translatable_count || 0)),
      failed: Number(pre.failed || 0),
    };
  }

  async function openArticle(articleId) {
    const prevMode = state.mode;
    if (prevMode !== 'article') state.listScrollY = window.scrollY;
    cancelPendingClickToggle();
    stopPrePoll();
    abortAllParaTranslations();
    closeSheet({ user: false, keepLayer: true });
    state.mode = 'article';
    state.article = null;
    state.openParas = new Set();
    state.paraErrors = new Map();
    state.showTitleZh = false;
    state.showAllZh = false;
    state.prePanelOpen = false;
    const root = rootEl();
    if (root) root.innerHTML = `<div class="py-16 text-center text-sm ph-ink-3">正在加载文章...</div>`;
    try {
      const art = await apiJson(`/api/articles/${articleId}?prefetch=1`);
      if (state.mode !== 'article') return; // user navigated away while loading
      state.article = art;
      state.favWords = new Set((art.favorite_words || []).map(normWord));
      state.lookedWords = new Set((art.lookups || []).map(l => normWord(l.surface_word)));
      initPreStatusFromArticle(art);
      if (prevMode !== 'article') pushLayerSafe('rd-article');
      renderArticleView();
      if (state.viewActive) {
        requestAnimationFrame(() => scrollToInstant(0));
      }
      if (art.pretranslate && (art.pretranslate.running || art.translated_count < art.translatable_count)) {
        startPrePoll(articleId);
      }
    } catch (e) {
      toast(`加载文章失败：${e.message}`);
      state.mode = 'list';
      state.article = null;
      renderListView();
      const y = state.listScrollY || 0;
      requestAnimationFrame(() => { if (state.viewActive) scrollToInstant(y); });
    }
  }

  function refreshToolbarMetrics() {
    const shell = rootEl()?.querySelector('.rd-shell');
    const tb = shell?.querySelector('.rd-toolbar');
    if (!shell || !tb) return;
    const h = Math.ceil(tb.getBoundingClientRect().height);
    if (h > 0) shell.style.setProperty('--rd-toolbar-h', `${h}px`);
  }

  function observeToolbar() {
    if (state.toolbarRO) {
      try { state.toolbarRO.disconnect(); } catch (_) {}
      state.toolbarRO = null;
    }
    const tb = rootEl()?.querySelector('.rd-toolbar');
    if (tb && typeof ResizeObserver !== 'undefined') {
      state.toolbarRO = new ResizeObserver(() => refreshToolbarMetrics());
      state.toolbarRO.observe(tb);
    }
    if (!state.resizeHandler) {
      state.resizeHandler = () => refreshToolbarMetrics();
    }
    window.addEventListener('resize', state.resizeHandler);
    refreshToolbarMetrics();
  }

  function detachScrollTracker() {
    if (state.scrollHandler) {
      window.removeEventListener('scroll', state.scrollHandler);
      state.scrollHandler = null;
    }
    if (state.progressTimer) {
      clearTimeout(state.progressTimer);
      state.progressTimer = null;
    }
    if (state.toolbarRO) {
      try { state.toolbarRO.disconnect(); } catch (_) {}
      state.toolbarRO = null;
    }
    if (state.resizeHandler) {
      window.removeEventListener('resize', state.resizeHandler);
    }
  }

  function attachScrollTracker(articleId) {
    detachScrollTracker();
    observeToolbar();
    state.lastSavedPara = state.article?.read_progress_para || 0;
    const onScroll = () => {
      const fill = document.getElementById('rdProgressFill');
      const wrap = document.getElementById('rdParasWrap');
      const tb = rootEl()?.querySelector('.rd-toolbar');
      if (fill && wrap) {
        // Progress is measured against the body text block (#rdParasWrap), excluding the cover/header
        const rect = wrap.getBoundingClientRect();
        const tbBottom = tb ? tb.getBoundingClientRect().bottom : 0;
        const viewH = window.innerHeight;
        const offset = tbBottom - rect.top;
        const denom = rect.height - Math.max(0, viewH - tbBottom);
        let pct;
        if (denom > 40) pct = (offset / denom) * 100;
        else pct = offset > 0 ? 100 : 0;
        pct = Math.min(100, Math.max(0, pct));
        fill.style.width = `${pct.toFixed(1)}%`;
      }
      clearTimeout(state.progressTimer);
      state.progressTimer = setTimeout(() => {
        if (!state.article || state.article.id !== articleId || state.mode !== 'article') return;
        const paras = rootEl()?.querySelectorAll('.rd-para[data-para-idx]');
        if (!paras || !paras.length) return;
        const tbEl = rootEl()?.querySelector('.rd-toolbar');
        // Save threshold follows the live bottom edge of the sticky toolbar
        const threshold = (tbEl ? tbEl.getBoundingClientRect().bottom : 100) + 60;
        let currentIdx = 0;
        for (const el of paras) {
          const rect = el.getBoundingClientRect();
          if (rect.top <= threshold) currentIdx = Number(el.dataset.paraIdx);
          else break;
        }
        if (currentIdx > state.lastSavedPara) {
          state.lastSavedPara = currentIdx;
          state.article.read_progress_para = currentIdx;
          fetch(`/api/articles/${articleId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ read_progress_para: currentIdx }),
          }).catch(() => {});
        }
      }, 900);
    };
    state.scrollHandler = onScroll;
    window.addEventListener('scroll', onScroll, { passive: true });
    onScroll();
  }

  // ─────────── Paragraph TTS (chunked, mutually exclusive with host word TTS) ───────────
  function chunkText(text, maxLen = 220) {
    const clean = String(text || '').trim();
    if (!clean) return [];
    const sentences = (clean.match(/[^.!?…]+[.!?…]*/g) || [clean]).map(s => s.trim()).filter(Boolean);
    const chunks = [];
    let cur = '';
    const pushCur = () => { if (cur) { chunks.push(cur); cur = ''; } };
    for (const s of sentences) {
      if (s.length <= maxLen) {
        if (!cur) cur = s;
        else if ((cur + ' ' + s).length <= maxLen) cur = cur + ' ' + s;
        else { pushCur(); cur = s; }
        continue;
      }
      pushCur();
      // Long sentence: split on word boundaries without dropping any tail text
      const words = s.split(/\s+/).filter(Boolean);
      let part = '';
      for (const w of words) {
        if (w.length > maxLen) {
          if (part) { chunks.push(part); part = ''; }
          for (let i = 0; i < w.length; i += maxLen) chunks.push(w.slice(i, i + maxLen));
          continue;
        }
        if (!part) part = w;
        else if ((part + ' ' + w).length <= maxLen) part = part + ' ' + w;
        else { chunks.push(part); part = w; }
      }
      if (part) chunks.push(part);
    }
    pushCur();
    return chunks.filter(Boolean);
  }

  function stopSpeaking() {
    state.speakGen = (state.speakGen || 0) + 1;
    if (state.activeAudio) {
      const a = state.activeAudio;
      state.activeAudio = null;
      try { a.onended = null; a.onerror = null; a.pause(); } catch (_) {}
    }
    state.activeSpeakQueue = null;
    const btn = state.activeSpeakBtn;
    state.activeSpeakBtn = null;
    if (btn) {
      btn.classList.remove('is-speaking');
      btn.innerHTML = SPEAK_IDLE_HTML;
    }
  }

  function speakParagraph(text, btn) {
    if (state.activeSpeakBtn === btn && (state.activeAudio || state.activeSpeakQueue)) {
      stopSpeaking();
      return;
    }
    stopSpeaking();
    const clean = String(text || '').trim();
    if (!clean) return;
    const chunks = chunkText(clean, 220);
    if (!chunks.length) return;
    const accent = api().getAccent ? api().getAccent() : 'es-ES';

    // Ensure host word TTS (and browser speechSynthesis fallback) never overlaps with paragraph audio
    try {
      const sw = api().stopWordSpeak;
      if (typeof sw === 'function') sw();
    } catch (_) {}
    try {
      if ('speechSynthesis' in window && window.speechSynthesis) window.speechSynthesis.cancel();
    } catch (_) {}

    const myGen = state.speakGen;
    let idx = 0;
    state.activeSpeakBtn = btn;
    state.activeSpeakQueue = chunks;
    if (btn) {
      btn.classList.add('is-speaking');
      btn.textContent = SPEAK_ACTIVE_HTML;
    }

    const handleSpeakError = () => {
      if (myGen !== state.speakGen) return;
      stopSpeaking();
      toast('朗读失败，请检查网络后重试');
    };

    const playNext = () => {
      if (myGen !== state.speakGen || state.activeSpeakBtn !== btn) return;
      if (idx >= chunks.length) { stopSpeaking(); return; }
      const u = `/api/tts?text=${encodeURIComponent(chunks[idx++])}&accent=${encodeURIComponent(accent)}`;
      let audio;
      try { audio = new Audio(u); } catch (_) { handleSpeakError(); return; }
      state.activeAudio = audio;
      let settled = false;
      const fail = () => {
        if (settled) return;
        settled = true;
        handleSpeakError();
      };
      audio.onended = () => {
        if (settled) return;
        settled = true;
        if (myGen !== state.speakGen) return;
        state.activeAudio = null;
        playNext();
      };
      audio.onerror = fail;
      let p;
      try { p = audio.play(); } catch (_) { fail(); return; }
      if (p && typeof p.catch === 'function') p.catch(fail);
    };
    playNext();
  }

  async function backToList(opts = {}) {
    const user = opts.user !== false;
    // NOTE: intentionally do NOT call /pretranslate/stop — background pre-translation keeps running.
    cancelPendingClickToggle();
    stopPrePoll();
    abortAllParaTranslations();
    stopSpeaking();
    detachScrollTracker();
    closeSheet({ user: false, keepLayer: true });
    state.mode = 'list';
    state.article = null;
    state.openParas = new Set();
    state.paraErrors = new Map();
    state.showAllZh = false;
    state.showTitleZh = false;
    state.prePanelOpen = false;
    if (user) markLayerClosedSafe('rd-article');
    const restoreY = state.listScrollY || 0;
    try {
      await Promise.all([loadSources(), loadArticles()]);
    } catch (e) {
      toast(`加载阅读列表失败：${e.message}`);
    }
    if (state.mode !== 'list' || !state.viewActive) return;
    renderListView();
    requestAnimationFrame(() => {
      if (state.mode === 'list' && state.viewActive) scrollToInstant(restoreY);
    });
  }

  function renderArticleView() {
    const art = state.article;
    const root = rootEl();
    if (!art || !root) return;
    cancelPendingClickToggle();
    // Re-render replaces the paragraph DOM: stop audio and drop detached button refs safely
    if (state.activeSpeakBtn) stopSpeaking();
    if (state.activeSpeakBtn && !state.activeSpeakBtn.isConnected) state.activeSpeakBtn = null;

    const mins = Math.max(1, Math.round((art.word_count || 0) / 160));
    const isManual = String(art.url || '').startsWith('manual://');

    const parasHtml = (art.paragraphs || []).map(p => {
      if (p.block_type === 'image') {
        const src = String(p.image_url || '').trim();
        if (!src || !/^https?:\/\//i.test(src)) return '';
        const cap = String(p.image_caption || '').trim();
        return `
          <figure class="rd-figure">
            <img src="${esc(src)}" alt="${esc(cap)}" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.closest('figure').style.display='none'">
            ${cap ? `<figcaption lang="es">${esc(cap)}</figcaption>` : ''}
          </figure>
        `;
      }
      const isOpen = state.showAllZh || state.openParas.has(p.para_idx);
      const errMsg = state.paraErrors.get(p.para_idx);
      const bcls = p.block_type === 'h2' ? 'rd-para-h2' : (p.block_type === 'quote' ? 'rd-para-quote' : '');
      let zhHtml = '';
      if (isOpen) {
        if (p.translation_zh) zhHtml = `<div class="rd-para-zh" lang="zh-CN">${esc(p.translation_zh)}</div>`;
        else if (errMsg) zhHtml = paraErrorBoxHtml(p.para_idx, errMsg);
        else zhHtml = `<div class="rd-para-zh is-loading" lang="zh-CN"><span class="rd-shimmer"></span></div>`;
      }
      return `
        <div class="rd-para ${bcls} ${isOpen ? 'is-open' : ''} ${isOpen && errMsg && !p.translation_zh ? 'has-error' : ''}" data-para-idx="${p.para_idx}">
          <div class="rd-para-es" lang="es">${renderTokenizedText(p.content_es)}</div>
          <div class="rd-para-zh-slot">${zhHtml}</div>
          <div class="rd-para-actions">
            <button type="button" class="rd-mini-btn" data-para-speak="${p.para_idx}" title="朗读本段" aria-label="朗读本段">${SPEAK_IDLE_HTML}</button>
            ${state.showAllZh ? '' : `<button type="button" class="rd-mini-btn rd-mini-toggle" data-para-toggle="${p.para_idx}" aria-label="${isOpen ? '收起译文' : '显示译文'}">${isOpen ? '收起' : '译'}</button>`}
          </div>
        </div>
      `;
    }).join('');

    if (!state.preStatus) initPreStatusFromArticle(art);
    const pv = prePillView(state.preStatus);
    const prePanelVisible = state.prePanelOpen && state.preStatus.total > 0;
    const tipHidden = safeStorageGet(TIP_HIDDEN_KEY) === '1';

    root.innerHTML = `
      <div class="rd-shell" style="--rd-font-size:${state.fontSize}rem;--rd-toolbar-h:60px;">
        <div class="rd-toolbar">
          <div class="rd-toolbar-inner">
            <button type="button" id="rdBackBtn" class="ph-btn rd-tool-btn px-3 rounded-xl text-xs font-semibold" title="返回文章列表" aria-label="返回文章列表">←<span class="rd-back-label ml-1">返回</span></button>
            <div class="rd-toolbar-actions">
              <button type="button" id="rdPrePill" class="rd-pre-pill ${pv.cls}" aria-expanded="${prePanelVisible ? 'true' : 'false'}" aria-controls="rdPrePanel" title="预译状态与操作">${pv.html}</button>
              <button type="button" id="rdFsDown" class="ph-btn rd-tool-btn rd-sq rounded-xl text-[11px] font-mono" title="缩小字号" aria-label="缩小字号">A-</button>
              <button type="button" id="rdFsUp" class="ph-btn rd-tool-btn rd-sq rounded-xl text-[11px] font-mono" title="放大字号" aria-label="放大字号">A+</button>
              <button type="button" id="rdToggleAllZh" class="ph-btn rd-tool-btn px-3 rounded-xl text-[11px] font-semibold">${state.showAllZh ? '隐藏全译' : '显示全译'}</button>
              <button type="button" id="rdMarkReadBtn" class="ph-btn rd-tool-btn px-3 rounded-xl text-[11px] font-semibold">${art.is_read ? '已读' : '标为已读'}</button>
            </div>
          </div>
          <div id="rdPrePanel" class="rd-pre-panel ${prePanelVisible ? '' : 'hidden'}"></div>
          <div class="rd-progress-track"><div id="rdProgressFill" class="rd-progress-fill"></div></div>
        </div>

        <article class="rd-paper">
          <header class="mb-5 space-y-3">
            <div class="rd-dateline">
              <span class="font-semibold px-2 py-0.5 rounded-full" style="background:var(--accent-soft);color:var(--accent);">${esc(art.source_name)}</span>
              ${art.published_at ? `<span>${fmtTime(art.published_at)}</span>` : ''}
              <span>约 ${mins} 分钟</span>
              ${art.author ? `<span>· ${esc(art.author)}</span>` : ''}
              ${!isManual ? `<a href="${esc(art.url)}" target="_blank" rel="noopener noreferrer" class="rd-src-link">原文 ↗</a>` : ''}
            </div>
            <h1 id="rdHeadline" class="rd-headline" lang="es" title="点击查看 / 翻译标题">${esc(art.title)}</h1>
            <div id="rdHeadlineZh" class="${state.showTitleZh && art.title_zh ? 'rd-headline-zh' : 'hidden'}" lang="zh-CN">${esc(art.title_zh || '')}</div>
            ${art.cover_image_url ? `<img class="rd-hero-cover" src="/api/articles/${art.id}/cover" loading="eager" decoding="async" alt="" onerror="this.style.display='none'">` : ''}
            <div class="rd-stats-strip">
              <span>总词数 <strong>${art.word_count || 0}</strong></span>
              <span>去重 <strong>${art.unique_word_count || 0}</strong></span>
              <span>生词本出现 <strong class="ph-accent-text">${art.fav_hit_count || 0}</strong></span>
              <span>本篇已查 <strong id="rdLookupStat">${art.lookup_count || 0}</strong></span>
            </div>
            ${!art.is_read && art.read_progress_para > 1 ? `
              <div class="rd-resume-bar">
                <span>上次读到第 <strong>${art.read_progress_para + 1}</strong> 段</span>
                <button type="button" id="rdResumeBtn" class="rd-btn-primary rd-tap px-3.5 rounded-lg text-[11px]">继续阅读</button>
              </div>` : ''}
            ${art.fetch_mode === 'summary_only' ? '<div class="rd-notice-warn text-xs">本源仅抓到摘要，可点击「原文 ↗」阅读完整报道，或复制到「导入 → 粘贴文本」。</div>' : ''}
            ${tipHidden ? '' : `
              <div id="rdTipBar" class="rd-tip-bar" role="note">
                <span><strong>单击段落</strong> 展开/收起中文</span>
                <span><strong>长按单词</strong> 查词根 · 英语同源词 · 语境义</span>
                <span class="hidden md:inline">桌面快捷：<strong>双击</strong> / <strong>Alt+点击</strong> 单词</span>
                <button type="button" id="rdTipClose" class="rd-tip-close" title="不再显示操作提示" aria-label="关闭操作提示">✕</button>
              </div>`}
          </header>

          <div id="rdParasWrap">${parasHtml}</div>
        </article>
      </div>
    `;

    document.getElementById('rdBackBtn')?.addEventListener('click', () => backToList({ user: true }));
    document.getElementById('rdResumeBtn')?.addEventListener('click', () => {
      const target = rootEl()?.querySelector(`.rd-para[data-para-idx="${art.read_progress_para}"]`);
      if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
    document.getElementById('rdFsDown')?.addEventListener('click', () => setFontSize(-0.08));
    document.getElementById('rdFsUp')?.addEventListener('click', () => setFontSize(0.08));
    document.getElementById('rdMarkReadBtn')?.addEventListener('click', async () => {
      const btn = document.getElementById('rdMarkReadBtn');
      const next = !art.is_read;
      if (btn) btn.disabled = true;
      try {
        await apiJson(`/api/articles/${art.id}`, { method: 'PATCH', body: JSON.stringify({ is_read: next }) });
        art.is_read = next ? 1 : 0;
        if (btn) btn.textContent = next ? '已读' : '标为已读';
        toast(next ? '已标记为已读' : '已取消已读');
      } catch (e) {
        toast(`操作失败：${e.message}`);
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    // Pre-translation pill + lightweight status/action panel
    document.getElementById('rdPrePill')?.addEventListener('click', () => {
      if (state.preStatus.total <= 0) return;
      state.prePanelOpen = !state.prePanelOpen;
      renderPrePanel();
    });
    document.getElementById('rdPrePanel')?.addEventListener('click', async (e) => {
      const btn = e.target.closest('[data-rd-pre-action]');
      if (!btn) return;
      const action = btn.dataset.rdPreAction;
      const artId = state.article?.id;
      if (!artId) return;
      if (action === 'refresh') {
        btn.disabled = true;
        await pollPreNow(artId);
        return;
      }
      if (action === 'stop') {
        btn.disabled = true;
        btn.textContent = '正在暂停...';
        try {
          await apiJson(`/api/articles/${artId}/pretranslate/stop`, { method: 'POST' });
        } catch (err) {
          toast(`暂停失败：${err.message}`);
        }
        if (!state.article || state.article.id !== artId || state.mode !== 'article') return;
        stopPrePoll();
        await pollPreNow(artId);
        toast('已暂停后台预译');
        return;
      }
      if (action === 'restart') {
        btn.disabled = true;
        btn.textContent = '正在触发...';
        stopPrePoll();
        try {
          const fresh = await apiJson(`/api/articles/${artId}?prefetch=1`);
          if (!state.article || state.article.id !== artId || state.mode !== 'article') return;
          if (fresh.pretranslate) {
            updatePrePill(fresh.pretranslate);
            startPrePoll(artId);
          } else {
            renderPrePanel();
          }
          toast('已重新触发后台预译');
        } catch (err) {
          toast(`触发失败：${err.message}`);
          if (state.article && state.article.id === artId && state.mode === 'article') {
            renderPrePanel();
            if (state.preStatus.running) startPrePoll(artId);
          }
        }
      }
    });
    renderPrePanel();

    document.getElementById('rdToggleAllZh')?.addEventListener('click', async () => {
      const artId = art.id;
      state.showAllZh = !state.showAllZh;
      const btn = document.getElementById('rdToggleAllZh');
      if (btn) btn.textContent = state.showAllZh ? '隐藏全译' : '显示全译';
      state.bulk = null;
      if (!state.showAllZh) {
        state.openParas.clear();
        state.paraErrors.clear();
        abortAllParaTranslations();
        renderArticleView();
        return;
      }
      // Immediate feedback, then pull latest pre-translated text from DB
      renderArticleView();
      try {
        const fresh = await apiJson(`/api/articles/${artId}?prefetch=1`);
        if (!state.article || state.article.id !== artId || state.mode !== 'article' || !state.showAllZh) return;
        const cur = state.article;
        if (fresh.title_zh) cur.title_zh = fresh.title_zh;
        const freshBy = new Map((fresh.paragraphs || []).map(p => [p.para_idx, p]));
        for (const p of cur.paragraphs || []) {
          const fp = freshBy.get(p.para_idx);
          if (fp && fp.translation_zh) {
            p.translation_zh = fp.translation_zh;
            state.paraErrors.delete(p.para_idx);
          }
        }
        if (fresh.translated_count != null) cur.translated_count = fresh.translated_count;
        if (fresh.translatable_count != null) cur.translatable_count = fresh.translatable_count;
        if (fresh.pretranslate) {
          state.preStatus = {
            running: !!fresh.pretranslate.running,
            translated: Number(fresh.pretranslate.translated || 0),
            total: Number(fresh.pretranslate.total || 0),
            failed: Number(fresh.pretranslate.failed || 0),
          };
        }
        renderArticleView();
        queueMissingTranslations();
      } catch (e) {
        if (!state.article || state.article.id !== artId || state.mode !== 'article' || !state.showAllZh) return;
        toast(`刷新译文失败：${e.message}`);
        renderArticleView();
        queueMissingTranslations();
      }
    });

    // Click headline to toggle Chinese title
    document.getElementById('rdHeadline')?.addEventListener('click', async () => {
      state.showTitleZh = !state.showTitleZh;
      const box = document.getElementById('rdHeadlineZh');
      if (!box) return;
      if (!state.showTitleZh) { box.classList.add('hidden'); return; }
      if (art.title_zh) {
        box.textContent = art.title_zh;
        box.classList.remove('hidden');
        box.classList.add('rd-headline-zh');
        return;
      }
      box.textContent = '正在翻译标题...';
      box.classList.remove('hidden');
      box.classList.add('rd-headline-zh');
      try {
        const res = await apiJson(`/api/articles/${art.id}/translate-title`, { method: 'POST' });
        if (!state.article || state.article.id !== art.id) return;
        art.title_zh = res.title_zh;
        state.article.title_zh = res.title_zh;
        if (state.showTitleZh) box.textContent = res.title_zh;
      } catch (e) {
        if (state.showTitleZh) box.textContent = `翻译失败：${e.message}`;
      }
    });

    // Dismissible gesture hint bar (remembered across sessions)
    document.getElementById('rdTipClose')?.addEventListener('click', (e) => {
      e.stopPropagation();
      safeStorageSet(TIP_HIDDEN_KEY, '1');
      document.getElementById('rdTipBar')?.remove();
    });

    bindParagraphGestures();
    attachScrollTracker(art.id);
  }

  function setFontSize(delta) {
    state.fontSize = Math.min(1.55, Math.max(0.95, Math.round((state.fontSize + delta) * 100) / 100));
    localStorage.setItem('ph_rd_fs', String(state.fontSize));
    const sh = rootEl()?.querySelector('.rd-shell');
    if (sh) sh.style.setProperty('--rd-font-size', `${state.fontSize}rem`);
  }

  // ─────────── Paragraph translation toggle (retry loop + timeout + concurrency) ───────────
  async function toggleParagraph(paraIdx) {
    const art = state.article;
    if (!art) return;
    const root = rootEl();
    const paraEl = root?.querySelector(`.rd-para[data-para-idx="${paraIdx}"]`);
    const slot = paraEl?.querySelector('.rd-para-zh-slot');
    const toggleBtn = paraEl?.querySelector(`[data-para-toggle="${paraIdx}"]`);
    const para = findPara(art, paraIdx);
    if (!paraEl || !slot || !para) return;

    // Error state: tapping the paragraph (or the explicit retry button) retries instead of collapsing
    if (isParaShown(paraIdx) && state.paraErrors.has(paraIdx) && !para.translation_zh) {
      retryParagraph(paraIdx);
      return;
    }

    if (state.showAllZh) {
      // Global reveal mode: individual paragraphs stay open; only kick off missing translations
      if (!para.translation_zh && !state.paraInflight.has(paraIdx)) retryParagraph(paraIdx);
      return;
    }

    if (state.openParas.has(paraIdx)) {
      state.openParas.delete(paraIdx);
      state.paraErrors.delete(paraIdx);
      paraEl.classList.remove('is-open', 'has-error');
      slot.innerHTML = '';
      if (toggleBtn) { toggleBtn.textContent = '译'; toggleBtn.setAttribute('aria-label', '显示译文'); }
      return;
    }

    state.openParas.add(paraIdx);
    state.paraErrors.delete(paraIdx);
    paraEl.classList.add('is-open');
    paraEl.classList.remove('has-error');
    if (toggleBtn) { toggleBtn.textContent = '收起'; toggleBtn.setAttribute('aria-label', '收起译文'); }

    if (para.translation_zh) {
      slot.innerHTML = `<div class="rd-para-zh" lang="zh-CN">${esc(para.translation_zh)}</div>`;
      return;
    }

    slot.innerHTML = `<div class="rd-para-zh is-loading" lang="zh-CN"><span class="rd-shimmer"></span></div>`;
    await fetchParagraphTranslation(paraIdx);
  }

  function retryParagraph(paraIdx) {
    const art = state.article;
    if (!art) return;
    const para = findPara(art, paraIdx);
    if (!para) return;
    if (para.translation_zh) {
      state.paraErrors.delete(paraIdx);
      if (isParaShown(paraIdx)) applyParaSlot(paraIdx, paraZhHtml(para));
      return;
    }
    state.paraErrors.delete(paraIdx);
    state.openParas.add(paraIdx);
    const paraEl = rootEl()?.querySelector(`.rd-para[data-para-idx="${paraIdx}"]`);
    if (paraEl) {
      paraEl.classList.add('is-open');
      paraEl.classList.remove('has-error');
      const toggleBtn = paraEl.querySelector(`[data-para-toggle="${paraIdx}"]`);
      if (toggleBtn) { toggleBtn.textContent = '收起'; toggleBtn.setAttribute('aria-label', '收起译文'); }
    }
    applyParaSlot(paraIdx, `<div class="rd-para-zh is-loading" lang="zh-CN"><span class="rd-shimmer"></span></div>`);
    fetchParagraphTranslation(paraIdx);
  }

  async function fetchParagraphTranslation(paraIdx) {
    const art = state.article;
    if (!art) return;
    const para = findPara(art, paraIdx);
    if (!para) return;
    if (para.translation_zh) {
      if (isParaShown(paraIdx)) applyParaSlot(paraIdx, paraZhHtml(para));
      return;
    }
    if (state.paraInflight.has(paraIdx)) return;
    const artId = art.id;
    const ctrl = new AbortController();
    state.paraInflight.set(paraIdx, ctrl);
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { ctrl.abort(); } catch (_) {}
    }, PARA_TRANS_TIMEOUT_MS);
    try {
      const res = await apiJson(`/api/articles/${artId}/paragraphs/${paraIdx}/translate`, {
        method: 'POST',
        signal: ctrl.signal,
      });
      if (!state.article || state.article.id !== artId) return;
      const target = findPara(state.article, paraIdx) || para;
      target.translation_zh = res.translation_zh;
      state.paraErrors.delete(paraIdx);
      if (isParaShown(paraIdx)) applyParaSlot(paraIdx, paraZhHtml(target));
    } catch (e) {
      if (e && e.name === 'AbortError' && !timedOut) return; // aborted on article leave / toggle off
      if (!state.article || state.article.id !== artId) return;
      const msg = timedOut ? '请求超时' : ((e && e.message) || '网络异常');
      state.paraErrors.set(paraIdx, msg);
      if (isParaShown(paraIdx)) applyParaSlot(paraIdx, paraErrorBoxHtml(paraIdx, msg));
    } finally {
      clearTimeout(timer);
      if (state.paraInflight.get(paraIdx) === ctrl) state.paraInflight.delete(paraIdx);
    }
  }

  // ─────────── Conflict-free Gesture State Machine ───────────
  function bindParagraphGestures() {
    const wrap = document.getElementById('rdParasWrap');
    if (!wrap) return;

    let pressTimer = null;
    let visualTimer = null;
    let startX = 0;
    let startY = 0;
    let pressingWordEl = null;
    let pressingParaIdx = -1;
    let moved = false;

    const finePointer = () => window.matchMedia('(hover: hover) and (pointer: fine)').matches;

    const clearTimers = () => {
      if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; }
      if (visualTimer) { clearTimeout(visualTimer); visualTimer = null; }
      if (pressingWordEl) { pressingWordEl.classList.remove('is-pressing'); pressingWordEl = null; }
    };

    wrap.addEventListener('pointerdown', (e) => {
      if (e.button !== undefined && e.button !== 0) return;
      if (e.target.closest('#rdSheet')) return; // taps inside the lookup sheet never start paragraph gestures
      if (e.target.closest('.rd-mini-btn') || e.target.closest('.rd-para-zh') || e.target.closest('.rd-retry-btn')) return;
      const paraEl = e.target.closest('.rd-para');
      if (!paraEl) return;

      clearTimers();
      // New gesture begins: any previous long-press suppression (and deferred desktop toggle) is over.
      // (Never clear the suppression when the current pointerdown belongs to the lookup sheet itself.)
      if (!e.target.closest('#rdSheet')) state.suppressClickUntil = 0;
      cancelPendingClickToggle();
      startX = e.clientX;
      startY = e.clientY;
      moved = false;
      pressingParaIdx = Number(paraEl.dataset.paraIdx);

      const wordEl = e.target.closest('.rd-word');
      if (wordEl) {
        pressingWordEl = wordEl;
        visualTimer = setTimeout(() => {
          if (pressingWordEl === wordEl && !moved) wordEl.classList.add('is-pressing');
        }, PRESS_VISUAL_MS);
        pressTimer = setTimeout(() => {
          pressTimer = null;
          if (moved || !wordEl || !wordEl.isConnected) return;
          // Guard against a second finger scrolling the page while this finger rests still
          const r = wordEl.getBoundingClientRect();
          const pad = 6;
          if (startX < r.left - pad || startX > r.right + pad || startY < r.top - pad || startY > r.bottom + pad) {
            wordEl.classList.remove('is-pressing');
            return;
          }
          wordEl.classList.remove('is-pressing');
          // Timestamp-based suppression: auto-expires, cannot get stuck
          state.suppressClickUntil = Date.now() + CLICK_SUPPRESS_MS;
          if (navigator.vibrate) {
            try { navigator.vibrate(12); } catch (_) {}
          }
          openWordLookup(wordEl, pressingParaIdx);
        }, LONG_PRESS_MS);
      }
    });

    wrap.addEventListener('pointermove', (e) => {
      if (!pressTimer && !visualTimer) return;
      // Cancellation is judged on the dominant axis; small diagonal jitter is tolerated
      const dx = Math.abs(e.clientX - startX);
      const dy = Math.abs(e.clientY - startY);
      if (dx > MOVE_CANCEL_PX || dy > MOVE_CANCEL_PX) {
        moved = true;
        clearTimers();
      }
    });

    wrap.addEventListener('pointerup', () => { clearTimers(); });
    wrap.addEventListener('pointercancel', () => { clearTimers(); moved = true; });

    // Suppress native long-press menu only on words
    wrap.addEventListener('contextmenu', (e) => {
      if (e.target.closest('.rd-word')) e.preventDefault();
    });

    // Click handler: short tap paragraph => toggle translation; Alt+click word => instant lookup
    wrap.addEventListener('click', (e) => {
      if (e.target.closest('#rdSheet')) return;
      const retryBtn = e.target.closest('[data-para-retry]');
      if (retryBtn) {
        e.stopPropagation();
        retryParagraph(Number(retryBtn.dataset.paraRetry));
        return;
      }
      const speakBtn = e.target.closest('[data-para-speak]');
      if (speakBtn) {
        e.stopPropagation();
        const idx = Number(speakBtn.dataset.paraSpeak);
        const p = findPara(state.article, idx);
        if (p) speakParagraph(p.content_es, speakBtn);
        return;
      }
      const toggleBtn = e.target.closest('[data-para-toggle]');
      if (toggleBtn) {
        e.stopPropagation();
        toggleParagraph(Number(toggleBtn.dataset.paraToggle));
        return;
      }
      if (e.target.closest('.rd-para-zh')) return;

      if (Date.now() < state.suppressClickUntil) {
        e.preventDefault();
        return;
      }
      if (moved) { moved = false; return; }

      const wordEl = e.target.closest('.rd-word');
      if (e.altKey && wordEl) {
        const paraEl = wordEl.closest('.rd-para');
        if (paraEl) {
          openWordLookup(wordEl, Number(paraEl.dataset.paraIdx));
          return;
        }
      }

      const paraEl = e.target.closest('.rd-para');
      if (!paraEl) return;
      const idx = Number(paraEl.dataset.paraIdx);
      if (finePointer()) {
        // Desktop: defer single-click toggle slightly so a double-click lookup never flashes the translation
        cancelPendingClickToggle();
        pendingClickToggle = {
          idx,
          paraEl,
          timer: setTimeout(() => {
            pendingClickToggle = null;
            if (state.mode !== 'article' || !paraEl.isConnected) return;
            toggleParagraph(idx);
          }, 230),
        };
      } else {
        toggleParagraph(idx);
      }
    });

    // Desktop shortcut: double-click word for instant lookup
    wrap.addEventListener('dblclick', (e) => {
      const wordEl = e.target.closest('.rd-word');
      const paraEl = e.target.closest('.rd-para');
      if (!wordEl || !paraEl) return;
      e.preventDefault();
      e.stopPropagation();
      cancelPendingClickToggle();
      state.suppressClickUntil = Date.now() + 350;
      openWordLookup(wordEl, Number(paraEl.dataset.paraIdx));
    });
  }

  // ─────────── Contextual Word Lookup Sheet ───────────
  function closeSheet(opts = {}) {
    const wasOpen = state.sheetOpen;
    cancelPendingClickToggle();
    state.sheetOpen = false;
    state.lookupSeq += 1; // invalidate any in-flight SSE stream
    if (state.sheetAbort) {
      const c = state.sheetAbort;
      state.sheetAbort = null;
      try { c.abort(); } catch (_) {}
    }
    if (state.selectedWordEl) {
      state.selectedWordEl.classList.remove('is-selected');
      state.selectedWordEl = null;
    }
    // Never let a stale long-press suppression swallow the next tap after closing the sheet
    state.suppressClickUntil = 0;
    const sheet = document.getElementById('rdSheet');
    const backdrop = document.getElementById('rdSheetBackdrop');
    if (sheet) {
      sheet.classList.remove('is-open', 'is-dragging');
      sheet.style.transform = '';
    }
    if (backdrop) backdrop.classList.remove('is-open');
    state.lookup = null;
    if (wasOpen) {
      if (opts.user && !opts.keepLayer) markLayerClosedSafe('rd-sheet');
      syncBodyLockSafe();
    }
  }

  async function openWordLookup(wordEl, paraIdx) {
    const art = state.article;
    if (!art) return;
    const surface = (wordEl.dataset.w || '').trim();
    if (!surface) return;
    const para = findPara(art, paraIdx);
    const sentence = extractContextSentence(para?.content_es || '', surface);

    if (state.selectedWordEl) state.selectedWordEl.classList.remove('is-selected');
    state.selectedWordEl = wordEl;
    wordEl.classList.add('is-selected', 'is-looked');
    state.lookedWords.add(normWord(surface));
    const statEl = document.getElementById('rdLookupStat');
    if (statEl) statEl.textContent = String(state.lookedWords.size);

    if (state.sheetAbort) {
      try { state.sheetAbort.abort(); } catch (_) {}
    }
    const ctrl = new AbortController();
    state.sheetAbort = ctrl;
    const seq = ++state.lookupSeq;

    state.lookup = {
      surface,
      lemma: surface,
      paraIdx,
      sentence,
      init: null,
      context: null,
      core: null,
      deep: null,
      data: null,
      isFav: false,
      loading: true,
      error: '',
      ui: { etymOpen: true, cogsOpen: false, famOpen: false, showAllCogs: false, showAllFam: false },
    };

    const wasOpen = state.sheetOpen;
    cancelPendingClickToggle();
    state.sheetOpen = true;
    lastPrePanelSig = '';
    const sheet = document.getElementById('rdSheet');
    const backdrop = document.getElementById('rdSheetBackdrop');
    const body = document.getElementById('rdSheetBody');
    if (body) body.scrollTop = 0; // new word always starts from the top
    if (sheet) {
      sheet.classList.remove('is-dragging');
      sheet.style.transform = '';
      sheet.classList.add('is-open');
    }
    if (backdrop) backdrop.classList.add('is-open');
    if (!wasOpen) {
      pushLayerSafe('rd-sheet');
      syncBodyLockSafe();
    }
    renderSheet(seq);

    const apiKey = api().getApiKey ? api().getApiKey() : '';
    try {
      const resp = await fetch(`/api/articles/${art.id}/word-lookup`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          word: surface,
          para_idx: paraIdx,
          context_sentence: sentence,
          api_key: apiKey || undefined,
        }),
        signal: ctrl.signal,
      });
      if (seq !== state.lookupSeq) return;
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `查词失败 (${resp.status})`);
      }

      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        if (seq !== state.lookupSeq || ctrl.signal.aborted) return;
        buf += dec.decode(value, { stream: true });
        let sep;
        while ((sep = buf.indexOf('\n\n')) !== -1) {
          const chunk = buf.slice(0, sep);
          buf = buf.slice(sep + 2);
          if (seq !== state.lookupSeq) return;
          handleLookupSseChunk(chunk, seq);
        }
      }
      if (seq !== state.lookupSeq) return;
      if (state.lookup) {
        state.lookup.loading = false;
        renderSheet(seq);
      }
    } catch (e) {
      if (e && e.name === 'AbortError') return;
      if (seq !== state.lookupSeq) return;
      if (state.lookup) {
        state.lookup.loading = false;
        state.lookup.error = e.message;
        renderSheet(seq);
      }
    }
  }

  function handleLookupSseChunk(chunk, seq) {
    if (seq !== undefined && seq !== state.lookupSeq) return;
    if (!state.lookup) return;
    let ev = 'message';
    const dataLines = [];
    for (const ln of chunk.split('\n')) {
      if (ln.startsWith('event:')) ev = ln.slice(6).trim();
      else if (ln.startsWith('data:')) dataLines.push(ln.slice(5).trim());
    }
    if (!dataLines.length) return;
    let payload;
    try { payload = JSON.parse(dataLines.join('\n')); } catch (_) { return; }

    if (ev === 'init') {
      state.lookup.init = payload;
      if (payload.lemma_guess) state.lookup.lemma = payload.lemma_guess;
    } else if (ev === 'context') {
      state.lookup.context = payload;
    } else if (ev === 'partial' && payload.delta && typeof payload.delta === 'object') {
      // Partial deltas may contain unvalidated fragments: only merge scalar display fields.
      // Arrays/objects (definitions, etymology, cognates...) wait for the authoritative `word` event.
      const dl = payload.delta;
      const next = { ...(state.lookup.core || {}) };
      for (const k of ['word', 'phonetic', 'syllables', 'inflection_note', 'cefr_level', 'part_of_speech', 'valid', 'is_verb', 'is_inflected']) {
        if (Object.prototype.hasOwnProperty.call(dl, k) && (dl[k] == null || typeof dl[k] !== 'object')) {
          next[k] = dl[k];
        }
      }
      state.lookup.core = next;
      if (typeof dl.word === 'string' && dl.word) state.lookup.lemma = dl.word;
    } else if (ev === 'core') {
      state.lookup.core = { ...(state.lookup.core || {}), ...payload };
      if (payload.word) state.lookup.lemma = payload.word;
    } else if (ev === 'deep') {
      state.lookup.deep = { ...(state.lookup.deep || {}), ...payload };
    } else if (ev === 'word') {
      state.lookup.data = payload.data || null;
      state.lookup.isFav = Boolean(payload.is_favorite);
      if (payload.data?.word) state.lookup.lemma = payload.data.word;
      state.lookup.loading = false;
      state.lookup.error = '';
    } else if (ev === 'error') {
      state.lookup.error = payload.detail || '解析失败';
      state.lookup.loading = false;
    } else if (ev === 'done') {
      state.lookup.loading = false;
      if (payload.lemma_word) state.lookup.lemma = payload.lemma_word;
    }
    renderSheet(seq);
  }

  function renderSheet(seq) {
    if (seq !== undefined && seq !== state.lookupSeq) return;
    if (!state.sheetOpen) return;
    const body = document.getElementById('rdSheetBody');
    const lk = state.lookup;
    if (!body || !lk) return;
    const prevScroll = body.scrollTop;

    const d = lk.data || {};
    const c = lk.core || {};
    const dp = lk.deep || {};
    const init = lk.init || {};
    const ui = lk.ui || (lk.ui = { etymOpen: true, cogsOpen: false, famOpen: false, showAllCogs: false, showAllFam: false });

    const wordDisplay = d.word || c.word || lk.lemma || lk.surface;
    const isInflected = wordDisplay.toLowerCase() !== lk.surface.toLowerCase();
    const inflectionNote = d.inflection_note || c.inflection_note || init.inflection_hint || '';
    const phonetic = d.phonetic || c.phonetic || init.phonetic || '';
    const syllables = d.syllables || c.syllables || init.syllables || '';
    const pos = d.part_of_speech || c.part_of_speech || '';
    const cefr = d.cefr_level || c.cefr_level || '';
    const defs = d.chinese_definitions || c.chinese_definitions || [];
    const etym = d.etymology_and_roots || dp.etymology_and_roots || null;
    const cogs = d.english_cognates || dp.english_cognates || [];
    const ffs = d.false_friends || dp.false_friends || [];
    const fam = d.word_family || dp.word_family || [];

    const rootPartsHtml = (() => {
      if (!etym) return '';
      const segs = [];
      if (etym.prefix?.part) segs.push(`<div class="rd-root-chip"><span class="font-mono font-bold text-xs ph-ink">${esc(etym.prefix.part)}</span><span class="text-[10px] ph-ink-3">${esc(etym.prefix.meaning || '前缀')}</span></div>`);
      if (etym.root?.part) segs.push(`<div class="rd-root-chip is-core"><span class="font-mono font-bold text-xs ph-accent-text">${esc(etym.root.part)}</span><span class="text-[10px] ph-ink-2">${esc(etym.root.meaning || '词根')}</span></div>`);
      if (etym.suffix?.part) segs.push(`<div class="rd-root-chip"><span class="font-mono font-bold text-xs ph-ink">${esc(etym.suffix.part)}</span><span class="text-[10px] ph-ink-3">${esc(etym.suffix.meaning || '后缀')}</span></div>`);
      return segs.join('<span class="ph-ink-3 text-xs font-bold self-center">+</span>');
    })();

    const etymBody = etym ? `
      ${rootPartsHtml ? `<div class="flex flex-wrap items-center gap-1.5">${rootPartsHtml}</div>` : ''}
      ${etym.origin ? `<p class="text-xs ph-ink-2 leading-relaxed mt-1.5">${esc(etym.origin)}</p>` : ''}
      ${etym.memory_tip ? `<div class="text-xs ph-accent-text font-medium mt-1.5">💡 ${esc(etym.memory_tip)}</div>` : ''}
    ` : (lk.loading ? '<div class="rd-shimmer" style="width:82%;"></div>' : '<div class="text-xs ph-ink-3">暂无词根数据</div>');

    const cogShown = ui.showAllCogs ? cogs : cogs.slice(0, 3);
    const cogsBody = cogs.length
      ? `<div class="space-y-1.5">${cogShown.map(cg => `
          <div class="rd-cog-card">
            <div class="flex items-baseline gap-2 flex-wrap">
              <span class="font-mono text-sm font-bold ph-ink" lang="en">${esc(cg.english_word)}</span>
              <span class="text-xs ph-ink-2">${esc(cg.meaning_zh || '')}</span>
            </div>
            ${cg.relation ? `<div class="text-[11px] ph-ink-3 mt-0.5 leading-snug">${esc(cg.relation)}</div>` : ''}
          </div>`).join('')}</div>
        ${cogs.length > 3 && !ui.showAllCogs ? `<button type="button" class="rd-fold-more" data-rd-fold-more="cogs">展开全部 ${cogs.length} 条同源词</button>` : ''}`
      : (lk.loading ? '<div class="rd-shimmer" style="width:65%;"></div>' : '<div class="text-xs ph-ink-3">无明显真实同源英语词</div>');

    const famShown = ui.showAllFam ? fam : fam.slice(0, 6);
    const famBody = fam.length
      ? `<div class="flex flex-wrap gap-1.5">
          ${famShown.map(f => `<button type="button" data-rd-jump-word="${esc(f.word)}" class="rd-fam-chip"><span class="font-semibold ph-ink" lang="es">${esc(f.word)}</span><span class="ph-ink-3">${esc(f.meaning || '')}</span></button>`).join('')}
        </div>
        ${fam.length > 6 && !ui.showAllFam ? `<button type="button" class="rd-fold-more" data-rd-fold-more="fam">展开全部 ${fam.length} 个词族词</button>` : ''}`
      : '';

    const defsHtml = defs.length
      ? defs.map(it => `<div class="text-sm ph-ink leading-relaxed">• <span class="font-medium">${esc(it.meaning)}</span>${it.context ? ` <span class="text-xs ph-ink-3">（${esc(it.context)}）</span>` : ''}</div>`).join('')
      : (lk.loading ? '<div class="rd-shimmer"></div>' : '<div class="text-xs ph-ink-3">暂无释义</div>');

    body.innerHTML = `
      <div class="space-y-4">
        <!-- Header -->
        <div class="rd-sheet-head">
          <div class="min-w-0" style="flex:1 1 8.5rem;">
            <div class="flex items-center flex-wrap gap-x-2 gap-y-1">
              <h2 class="rd-sheet-word" lang="es">${esc(wordDisplay)}</h2>
              ${cefr ? `<span class="rd-sheet-cefr">${esc(cefr)}</span>` : ''}
              ${pos ? `<span class="rd-sheet-pos">${esc(pos)}</span>` : ''}
            </div>
            ${isInflected || inflectionNote ? `<div class="rd-sheet-sub">文中词形 <span class="font-mono font-semibold" lang="es">${esc(lk.surface)}</span>${inflectionNote ? ` · ${esc(inflectionNote)}` : ''}</div>` : ''}
            ${phonetic || syllables ? `<div class="rd-sheet-phon">${esc(phonetic)}${syllables ? ` · ${esc(syllables)}` : ''}</div>` : ''}
          </div>
          <div class="rd-sheet-tools">
            <button type="button" id="rdShOpenDictTop" class="ph-btn rd-tap px-2.5 h-10 rounded-xl text-[11px] font-semibold" title="打开完整词条与变位表">完整词条</button>
            <button type="button" id="rdShSpeak" class="ph-btn rd-tap w-10 h-10 rounded-xl flex items-center justify-center" title="发音" aria-label="发音">🔊</button>
            <button type="button" id="rdShFav" class="ph-btn rd-tap px-2.5 h-10 rounded-xl text-xs font-semibold ${lk.isFav ? 'ph-accent-text' : ''}" title="${lk.isFav ? '移出生词本' : '加入生词本'}">${lk.isFav ? '★ 已收藏' : '☆ 收藏'}</button>
            <button type="button" id="rdShClose" class="ph-btn-ghost rd-tap w-10 h-10 rounded-xl flex items-center justify-center" title="关闭" aria-label="关闭">✕</button>
          </div>
        </div>

        ${lk.error ? `<div class="rd-error-box text-xs px-3 py-2">${esc(lk.error)}</div>` : ''}

        <!-- Context meaning (article-specific) -->
        ${lk.context ? `
          <div class="rd-ctx-box space-y-0.5">
            <div class="flex items-center gap-1.5 text-[10px] font-bold uppercase tracking-wider ph-accent-text">
              <span>本文语境义</span>
              ${lk.context.pos_in_context ? `<span class="font-mono opacity-80">· ${esc(lk.context.pos_in_context)}</span>` : ''}
            </div>
            <div class="text-sm font-bold ph-ink">${esc(lk.context.context_meaning)}</div>
            ${lk.context.grammar_hint ? `<div class="text-[11px] ph-ink-2">${esc(lk.context.grammar_hint)}</div>` : ''}
          </div>
        ` : (lk.loading && lk.sentence ? '<div class="rd-ctx-box text-xs ph-ink-3">正在结合原句分析语境义...</div>' : '')}

        <!-- Core Chinese Definitions -->
        <div class="space-y-1.5">
          <div class="rd-sec-title">核心释义</div>
          ${defsHtml}
        </div>

        ${ffs.length ? `
          <div class="space-y-1.5">
            ${ffs.map(f => `<div class="rd-ff-box text-xs"><strong class="rd-ff-title">⚠ 假朋友 <span lang="en">${esc(f.english_word)}</span></strong>：<span class="ph-ink-2">${esc(f.warning || '')}</span></div>`).join('')}
          </div>
        ` : ''}

        <!-- Etymology & Roots (expanded by default) -->
        <details class="rd-fold" data-fold="etym" ${ui.etymOpen ? 'open' : ''}>
          <summary class="rd-fold-summary"><span>词源与词根拆解</span><span class="rd-chev">▾</span></summary>
          <div class="rd-fold-body">${etymBody}</div>
        </details>

        <!-- English Cognates (collapsed by default, top 3 + expand all) -->
        <details class="rd-fold" data-fold="cogs" ${ui.cogsOpen ? 'open' : ''}>
          <summary class="rd-fold-summary"><span>同词根英文同源词</span>${cogs.length ? `<span class="rd-fold-count">${cogs.length}</span>` : ''}<span class="rd-chev">▾</span></summary>
          <div class="rd-fold-body">${cogsBody}</div>
        </details>

        <!-- Word family (collapsed by default) -->
        ${fam.length || lk.loading ? `
        <details class="rd-fold" data-fold="fam" ${ui.famOpen ? 'open' : ''}>
          <summary class="rd-fold-summary"><span>同词根西语词族</span>${fam.length ? `<span class="rd-fold-count">${fam.length}</span>` : ''}<span class="rd-chev">▾</span></summary>
          <div class="rd-fold-body">${famBody || '<div class="text-xs ph-ink-3">暂无词族数据</div>'}</div>
        </details>` : ''}

        <!-- Footer Actions -->
        <div class="rd-sheet-footer">
          <button type="button" id="rdShOpenDict" class="rd-btn-primary rd-tap flex-1 py-2.5 rounded-xl text-xs" style="min-width:9rem;">完整词条（变位表）</button>
          ${lk.sentence ? '<button type="button" id="rdShCopySent" class="ph-btn rd-tap px-4 py-2.5 rounded-xl text-xs font-semibold">复制原句</button>' : ''}
        </div>
      </div>
    `;

    // Preserve scroll position across streaming re-renders
    body.scrollTop = prevScroll;

    body.querySelectorAll('details[data-fold]').forEach(det => {
      det.addEventListener('toggle', () => {
        if (state.lookup !== lk) return;
        const map = { etym: 'etymOpen', cogs: 'cogsOpen', fam: 'famOpen' };
        const key = map[det.dataset.fold];
        if (key) ui[key] = det.open;
      });
    });

    const openFullDict = () => {
      closeSheet({ user: true });
      if (api().openDictWord) api().openDictWord(wordDisplay);
    };

    document.getElementById('rdShClose')?.addEventListener('click', () => closeSheet({ user: true }));
    document.getElementById('rdShSpeak')?.addEventListener('click', (e) => {
      stopSpeaking(); // paragraph audio must stop before host word TTS starts
      if (api().speakWord) api().speakWord(wordDisplay, 0.92, e.currentTarget);
    });
    document.getElementById('rdShFav')?.addEventListener('click', async () => {
      const para = findPara(state.article, lk.paraIdx);
      const meaning = lk.context?.context_meaning || defs[0]?.meaning || '';
      try {
        if (lk.isFav) {
          await apiJson(`/api/favorites/${encodeURIComponent(wordDisplay)}`, { method: 'DELETE' });
          lk.isFav = false;
          state.favWords.delete(normWord(wordDisplay));
          toast(`已移出生词本：${wordDisplay}`);
        } else {
          await apiJson('/api/favorites', {
            method: 'POST',
            body: JSON.stringify({
              word: wordDisplay,
              meaning,
              part_of_speech: pos,
              cefr_level: cefr,
              phonetic,
              memory_tip: etym?.memory_tip || '',
              example_es: lk.sentence || '',
              example_zh: para?.translation_zh || '',
              source_article_id: state.article?.id || null,
              source_title: state.article?.title || '',
            }),
          });
          lk.isFav = true;
          state.favWords.add(normWord(wordDisplay));
          toast(`已收藏「${wordDisplay}」（附原句）`);
        }
        if (api().loadStats) api().loadStats();
        if (state.lookup === lk) renderSheet(state.lookupSeq);
        // Refresh subtle fav underline in DOM
        rootEl()?.querySelectorAll('.rd-word').forEach(sp => {
          sp.classList.toggle('is-fav', state.favWords.has(normWord(sp.dataset.w)));
        });
      } catch (e) {
        toast(`操作失败：${e.message}`);
      }
    });
    document.getElementById('rdShOpenDict')?.addEventListener('click', openFullDict);
    document.getElementById('rdShOpenDictTop')?.addEventListener('click', openFullDict);
    document.getElementById('rdShCopySent')?.addEventListener('click', () => {
      if (api().copyText) api().copyText(lk.sentence, '原句');
    });
    body.querySelectorAll('[data-rd-jump-word]').forEach(b => {
      b.addEventListener('click', () => {
        const w = b.dataset.rdJumpWord;
        closeSheet({ user: true });
        if (api().openDictWord) api().openDictWord(w);
      });
    });
    body.querySelectorAll('[data-rd-fold-more]').forEach(b => {
      b.addEventListener('click', () => {
        if (state.lookup !== lk) return;
        if (b.dataset.rdFoldMore === 'cogs') ui.showAllCogs = true;
        else if (b.dataset.rdFoldMore === 'fam') ui.showAllFam = true;
        renderSheet(state.lookupSeq); // explicit live seq: still valid for this lookup
      });
    });
  }

  // ─────────── Public lifecycle hooks ───────────
  window.PalabraReader = {
    async onEnter() {
      state.viewActive = true;
      ensureOverlays();
      if (state.mode === 'article' && state.article) {
        renderArticleView();
        if (state.showAllZh) queueMissingTranslations();
        if ((state.article.translated_count || 0) < (state.article.translatable_count || 0) || (state.preStatus && state.preStatus.running)) {
          startPrePoll(state.article.id);
        }
        return;
      }
      const root = rootEl();
      if (root && !root.innerHTML.trim()) {
        root.innerHTML = `<div class="py-14 text-center text-sm ph-ink-3">正在加载文章库...</div>`;
      }
      try {
        await Promise.all([loadSources(), loadArticles()]);
        if (!state.viewActive) return;
        renderListView();
      } catch (e) {
        toast(`加载阅读列表失败：${e.message}`);
      }
    },
    onLeave() {
      state.viewActive = false;
      cancelPendingClickToggle();
      stopPrePoll();
      abortAllParaTranslations();
      stopSpeaking();
      detachScrollTracker();
      closeSheet({ user: false, keepLayer: true });
    },
    // Called by host popstate / back button: close ONLY the top-most reader layer.
    // Never calls history.back(); the host owns history bookkeeping.
    handleBack() {
      if (state.sheetOpen) { closeSheet({ user: false }); return true; }
      if (isModalOpen('rdImportModal')) { closeModal('rdImportModal', { user: false }); return true; }
      if (isModalOpen('rdSourcesModal')) { closeModal('rdSourcesModal', { user: false }); return true; }
      if (state.mode === 'article') { backToList({ user: false }); return true; }
      return false;
    },
    // Stop reader paragraph audio & reset button state (called by host before word TTS)
    stopSpeak() {
      stopSpeaking();
    },
  };

  // Boot handshake: index.html's inline script runs BEFORE this file loads, so a deep link
  // or refresh on ?view=read calls switchView('read') while window.PalabraReader is still
  // undefined and the reader view would stay blank. If the view is already active, enter now.
  (function bootIfReaderActive() {
    const viewEl = document.getElementById('viewRead');
    if (!viewEl || viewEl.classList.contains('hidden')) return;
    const st = (window.history && window.history.state) || {};
    if (st.phView && st.phView !== 'read') return;
    try {
      Promise.resolve(window.PalabraReader.onEnter()).catch(() => {});
    } catch (_) {}
  })();
})();
