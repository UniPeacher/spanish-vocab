/* PalabraHub Reader — M1 Core Loop
 * - Pre-seeded Spanish RSS sources (BBC Mundo, DW Español, France24, El País) + custom RSS + URL/text import
 * - Silent background pre-translation on article open (hidden by default; click paragraph = instant reveal)
 * - Conflict-free gesture state machine:
 *     * Short tap on paragraph => toggle Chinese translation
 *     * Long-press (380ms) on word (mobile/desktop) => contextual lookup sheet (meaning + roots + EN cognates)
 *     * Desktop quick shortcuts: double-click word or Alt+click word => instant lookup
 *     * Scroll > 8px cancels press
 * - One-click add to PalabraHub favorites with original sentence & translation
 */
(() => {
  'use strict';

  const WORD_RE = /([A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+)/g;
  const LONG_PRESS_MS = 380;
  const PRESS_VISUAL_MS = 110;
  const MOVE_CANCEL_PX = 8;

  const state = {
    mode: 'list', // 'list' | 'article'
    sources: [],
    articles: [],
    filterSourceId: null, // null=all, 0=manual, >0=source id
    filterStatus: 'all',  // 'all' | 'unread'
    searchQ: '',
    refreshing: false,

    // Active article
    article: null,
    openParas: new Set(),
    showTitleZh: false,
    showAllZh: false,
    favWords: new Set(),
    lookedWords: new Set(),
    fontSize: Number(localStorage.getItem('ph_rd_fs') || '1.16') || 1.16,
    prePollTimer: null,
    activeAudio: null,
    activeSpeakBtn: null,
    activeSpeakQueue: null,
    progressTimer: null,
    lastSavedPara: 0,
    scrollHandler: null,

    // Word lookup sheet state
    sheetOpen: false,
    sheetAbort: null,
    selectedWordEl: null,
    lookup: null, // { surface, lemma, sentence, paraIdx, init, context, data, isFav, loading, error }
  };

  function api() {
    return window.__PH_API__ || {};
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
      <div id="rdSheetBackdrop" class="rd-sheet-backdrop"></div>
      <aside id="rdSheet" class="rd-sheet" role="dialog" aria-modal="true" aria-label="单词解析">
        <div class="rd-sheet-handle"></div>
        <div id="rdSheetBody" class="rd-sheet-body ph-scroll"></div>
      </aside>

      <div id="rdImportModal" class="rd-modal-backdrop hidden" role="dialog" aria-modal="true">
        <div class="rd-modal space-y-4">
          <div class="flex items-center justify-between">
            <h3 class="text-base font-bold ph-ink">导入西语文章</h3>
            <button type="button" data-rd-close="rdImportModal" class="ph-btn-ghost w-8 h-8 rounded-lg flex items-center justify-center" aria-label="关闭">✕</button>
          </div>
          <div class="flex gap-1.5 p-1 rounded-xl ph-segment">
            <button type="button" id="rdImpTabUrl" class="ph-nav-tab is-active flex-1 py-1.5 rounded-lg text-xs font-semibold">粘贴链接 (URL)</button>
            <button type="button" id="rdImpTabText" class="ph-nav-tab flex-1 py-1.5 rounded-lg text-xs font-semibold">粘贴文本</button>
          </div>
          <div id="rdImpPanelUrl" class="space-y-2.5">
            <label class="block text-xs font-medium ph-ink-2">文章链接（支持 BBC Mundo、DW、France24 及常规新闻页）</label>
            <input id="rdImpUrlInput" type="url" class="w-full px-3 py-2.5 rounded-xl border text-sm ph-input" style="border-color:var(--border);background:var(--bg);" placeholder="https://www.bbc.com/mundo/articles/...">
          </div>
          <div id="rdImpPanelText" class="hidden space-y-2.5">
            <label class="block text-xs font-medium ph-ink-2">标题（可选）</label>
            <input id="rdImpTitleInput" type="text" class="w-full px-3 py-2 rounded-xl border text-sm ph-input" style="border-color:var(--border);background:var(--bg);" placeholder="例如：Mi artículo de práctica">
            <label class="block text-xs font-medium ph-ink-2">西语正文（空行分段）</label>
            <textarea id="rdImpTextInput" rows="7" class="w-full px-3 py-2.5 rounded-xl border text-sm ph-input" style="border-color:var(--border);background:var(--bg);" placeholder="粘贴任意西班牙语文章正文..."></textarea>
          </div>
          <div id="rdImpErr" class="hidden text-xs text-red-600 bg-red-50 dark:bg-red-950/40 rounded-lg px-3 py-2"></div>
          <div class="flex justify-end gap-2 pt-1">
            <button type="button" data-rd-close="rdImportModal" class="ph-btn px-4 py-2 rounded-xl text-xs font-semibold">取消</button>
            <button type="button" id="rdImpSubmitBtn" class="ph-btn-accent px-4 py-2 rounded-xl text-xs font-semibold">导入并开始阅读</button>
          </div>
        </div>
      </div>

      <div id="rdSourcesModal" class="rd-modal-backdrop hidden" role="dialog" aria-modal="true">
        <div class="rd-modal space-y-4">
          <div class="flex items-center justify-between">
            <h3 class="text-base font-bold ph-ink">RSS 订阅源管理</h3>
            <button type="button" data-rd-close="rdSourcesModal" class="ph-btn-ghost w-8 h-8 rounded-lg flex items-center justify-center" aria-label="关闭">✕</button>
          </div>
          <div id="rdSourcesList" class="space-y-2"></div>
          <div class="pt-3 border-t space-y-2.5" style="border-color:var(--border);">
            <div class="text-xs font-semibold ph-ink-2">添加自定义 RSS / Atom 源</div>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <input id="rdNewSrcName" type="text" class="px-3 py-2 rounded-xl border text-xs ph-input" style="border-color:var(--border);background:var(--bg);" placeholder="名称（如 EFE）">
              <input id="rdNewSrcUrl" type="url" class="sm:col-span-2 px-3 py-2 rounded-xl border text-xs ph-input" style="border-color:var(--border);background:var(--bg);" placeholder="https://.../rss.xml">
            </div>
            <div id="rdSrcErr" class="hidden text-xs text-red-600"></div>
            <div class="flex justify-end">
              <button type="button" id="rdAddSrcBtn" class="ph-btn-accent px-4 py-2 rounded-xl text-xs font-semibold">校验并添加</button>
            </div>
          </div>
        </div>
      </div>
    `;
    const wrap = document.createElement('div');
    wrap.innerHTML = html;
    document.body.appendChild(wrap);
    bindOverlayEvents();
  }

  function bindOverlayEvents() {
    document.getElementById('rdSheetBackdrop').addEventListener('click', closeSheet);
    document.addEventListener('click', (e) => {
      const closeBtn = e.target.closest('[data-rd-close]');
      if (closeBtn) {
        document.getElementById(closeBtn.dataset.rdClose)?.classList.add('hidden');
      }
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
        document.getElementById('rdImportModal').classList.add('hidden');
        document.getElementById('rdImpUrlInput').value = '';
        document.getElementById('rdImpTitleInput').value = '';
        document.getElementById('rdImpTextInput').value = '';
        toast(res.fetch_mode === 'summary_only' ? '已导入（仅抓取到摘要）' : `已导入《${res.title.slice(0, 22)}》`);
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
        renderListView();
      } catch (e) {
        err.textContent = e.message;
        err.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        btn.textContent = '校验并添加';
      }
    });

    // Esc closes sheet / modals
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (state.sheetOpen) closeSheet();
        else {
          document.getElementById('rdImportModal')?.classList.add('hidden');
          document.getElementById('rdSourcesModal')?.classList.add('hidden');
        }
      }
    });
  }

  // ─────────── Data loading ───────────
  async function loadSources() {
    const data = await apiJson('/api/rss/sources');
    state.sources = data.sources || [];
  }

  async function loadArticles() {
    const p = new URLSearchParams();
    if (state.filterSourceId !== null) p.set('source_id', String(state.filterSourceId));
    if (state.filterStatus !== 'all') p.set('status', state.filterStatus);
    if (state.searchQ.trim()) p.set('q', state.searchQ.trim());
    p.set('limit', '50');
    const data = await apiJson(`/api/articles?${p.toString()}`);
    state.articles = data.items || [];
  }

  async function refreshAllSources() {
    if (state.refreshing) return;
    state.refreshing = true;
    renderListView();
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
      renderListView();
    }
  }

  // ─────────── Sources modal list ───────────
  function renderSourcesModalList() {
    const box = document.getElementById('rdSourcesList');
    if (!box) return;
    box.innerHTML = state.sources.map(s => `
      <div class="flex items-center justify-between gap-2 p-2.5 rounded-xl border" style="border-color:var(--border);background:var(--bg);">
        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-2">
            <span class="text-xs font-bold ph-ink truncate">${esc(s.name)}</span>
            <span class="text-[10px] px-1.5 py-0.5 rounded-full ph-ink-3" style="background:var(--surface);border:1px solid var(--border);">${esc(s.category)}</span>
            ${s.last_status === 'error' ? `<span class="text-[10px] text-red-600" title="${esc(s.last_error)}">异常</span>` : ''}
          </div>
          <div class="text-[11px] font-mono ph-ink-3 truncate mt-0.5">${esc(s.url)}</div>
          <div class="text-[10px] ph-ink-3 mt-0.5">已导入 ${s.article_count || 0} 篇${s.last_fetched_at ? ` · 上次 ${fmtTime(s.last_fetched_at)}` : ''}</div>
        </div>
        <div class="flex items-center gap-1.5 flex-shrink-0">
          <button type="button" data-rd-fetch-src="${s.id}" class="ph-btn px-2 py-1 rounded-lg text-[11px] font-semibold">拉取</button>
          <button type="button" data-rd-toggle-src="${s.id}" data-enabled="${s.enabled ? 1 : 0}" class="px-2 py-1 rounded-lg text-[11px] font-semibold border cursor-pointer" style="${s.enabled ? 'background:var(--accent-soft);border-color:var(--accent-border);color:var(--accent);' : 'background:var(--surface);border-color:var(--border);color:var(--ink-3);'}">${s.enabled ? '已启用' : '已停用'}</button>
          <button type="button" data-rd-del-src="${s.id}" class="ph-btn-ghost w-7 h-7 rounded-lg text-xs" title="删除源">✕</button>
        </div>
      </div>
    `).join('');

    box.querySelectorAll('[data-rd-toggle-src]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const id = Number(btn.dataset.rdToggleSrc);
        const en = btn.dataset.enabled !== '1';
        await apiJson(`/api/rss/sources/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled: en }) });
        await loadSources();
        renderSourcesModalList();
        renderListView();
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
          renderListView();
        } finally {
          btn.disabled = false; btn.textContent = '拉取';
        }
      });
    });
    box.querySelectorAll('[data-rd-del-src]').forEach(btn => {
      btn.addEventListener('click', async () => {
        if (!confirm('删除该订阅源？（已导入的文章会保留）')) return;
        const id = Number(btn.dataset.rdDelSrc);
        await apiJson(`/api/rss/sources/${id}`, { method: 'DELETE' });
        await loadSources();
        renderSourcesModalList();
        renderListView();
      });
    });
  }

  // ─────────── Render List View ───────────
  function renderListView() {
    const root = rootEl();
    if (!root) return;
    const chips = [
      `<button type="button" data-rd-src="" class="rd-chip ${state.filterSourceId === null && state.filterStatus === 'all' ? 'is-active' : ''}">全部</button>`,
      `<button type="button" data-rd-status="unread" class="rd-chip ${state.filterStatus === 'unread' ? 'is-active' : ''}">未读</button>`,
      `<button type="button" data-rd-status="read" class="rd-chip ${state.filterStatus === 'read' ? 'is-active' : ''}">已读</button>`,
      ...state.sources.filter(s => s.enabled || (s.article_count > 0)).map(s =>
        `<button type="button" data-rd-src="${s.id}" class="rd-chip ${state.filterSourceId === s.id ? 'is-active' : ''}">${esc(s.name)}${s.unread_count ? `<span class="opacity-60 font-mono">${s.unread_count}</span>` : ''}</button>`
      ),
      `<button type="button" data-rd-src="0" class="rd-chip ${state.filterSourceId === 0 ? 'is-active' : ''}">手动导入</button>`,
    ].join('');

    const cards = state.articles.length
      ? state.articles.map(a => {
          const mins = Math.max(1, Math.round((a.word_count || 0) / 160));
          const allTrans = a.para_count > 0 && a.translated_count >= a.para_count;
          const pct = a.para_count > 0 ? Math.min(100, Math.round(((a.read_progress_para || 0) / a.para_count) * 100)) : 0;
          const thumbHtml = a.cover_image_url
            ? `<img class="rd-card-thumb" src="/api/articles/${a.id}/cover" loading="lazy" alt="" onerror="this.style.display='none'">`
            : '';
          return `
            <article class="rd-card ${a.is_read ? 'is-read' : ''}" data-rd-open="${a.id}">
              <div class="flex items-center justify-between gap-2 text-[11px] ph-ink-3 mb-1.5">
                <div class="flex items-center gap-2 min-w-0 flex-wrap">
                  <span class="font-semibold px-2 py-0.5 rounded-full" style="background:var(--accent-soft);color:var(--accent);">${esc(a.source_name)}</span>
                  <span>${fmtTime(a.published_at || a.created_at)}</span>
                  <span>· ${a.word_count || 0} 词 · 约 ${mins} 分钟</span>
                  ${a.fetch_mode === 'summary_only' ? '<span class="text-amber-600 font-semibold">仅摘要</span>' : ''}
                  ${a.is_read ? '<span class="text-[10px] font-semibold ph-ink-3">已读</span>' : (pct > 5 ? `<span class="text-[10px] font-mono ph-accent-text">读至 ${pct}%</span>` : '')}
                </div>
                <div class="flex items-center gap-1.5 flex-shrink-0">
                  ${allTrans ? '<span class="text-[10px] font-semibold px-1.5 py-0.5 rounded" style="background:rgba(31,122,76,0.1);color:#1f7a4c;">已预译</span>' : (a.translated_count > 0 ? `<span class="text-[10px] font-mono ph-ink-3">${a.translated_count}/${a.para_count}</span>` : '')}
                  ${a.lookup_count > 0 ? `<span class="text-[10px] font-mono ph-accent-text">查${a.lookup_count}</span>` : ''}
                  <button type="button" data-rd-del-art="${a.id}" class="ph-btn-ghost w-7 h-7 rounded-lg text-xs" title="删除文章">✕</button>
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
        }).join('')
      : `
        <div class="text-center py-14 px-6 rounded-2xl border space-y-3" style="background:var(--surface);border-color:var(--border);">
          <div class="text-lg font-serif font-semibold ph-ink">还没有文章</div>
          <p class="text-xs ph-ink-3 max-w-sm mx-auto">点击右上角「刷新订阅」从 BBC Mundo / DW / France24 拉取最新西语新闻，或手动粘贴文章链接与正文。</p>
          <div class="flex justify-center gap-2 pt-2">
            <button type="button" id="rdEmptyRefresh" class="ph-btn-accent px-4 py-2 rounded-xl text-xs font-semibold">刷新订阅</button>
            <button type="button" id="rdEmptyImport" class="ph-btn px-4 py-2 rounded-xl text-xs font-semibold">导入文章</button>
          </div>
        </div>
      `;

    root.innerHTML = `
      <div class="rd-shell space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 class="font-serif text-2xl font-semibold ph-ink tracking-tight">阅读识词</h1>
            <p class="text-xs ph-ink-3 mt-0.5">打开文章后台静默预译 · 单击段落即看中文 · 长按单词查词根与英语同源词</p>
          </div>
          <div class="flex items-center gap-2">
            <button type="button" id="rdSourcesBtn" class="ph-btn px-3 py-2 rounded-xl text-xs font-semibold">订阅源</button>
            <button type="button" id="rdImportBtn" class="ph-btn px-3 py-2 rounded-xl text-xs font-semibold">+ 导入</button>
            <button type="button" id="rdRefreshBtn" class="ph-btn-accent px-3.5 py-2 rounded-xl text-xs font-semibold inline-flex items-center gap-1.5" ${state.refreshing ? 'disabled' : ''}>
              <span class="${state.refreshing ? 'animate-spin inline-block' : ''}">↻</span>
              <span>${state.refreshing ? '拉取中...' : '刷新订阅'}</span>
            </button>
          </div>
        </div>

        <div class="flex flex-col sm:flex-row sm:items-center gap-2">
          <div class="flex items-center gap-1.5 overflow-x-auto pb-1 no-scrollbar flex-1">${chips}</div>
          <input id="rdSearchInput" type="search" value="${esc(state.searchQ)}" class="px-3 py-1.5 rounded-xl border text-xs ph-input sm:w-48" style="border-color:var(--border);background:var(--surface);" placeholder="搜索文章标题...">
        </div>
        <div class="space-y-3">${cards}</div>
      </div>
    `;

    document.getElementById('rdRefreshBtn')?.addEventListener('click', refreshAllSources);
    document.getElementById('rdEmptyRefresh')?.addEventListener('click', refreshAllSources);
    const openImport = () => document.getElementById('rdImportModal')?.classList.remove('hidden');
    document.getElementById('rdImportBtn')?.addEventListener('click', openImport);
    document.getElementById('rdEmptyImport')?.addEventListener('click', openImport);
    document.getElementById('rdSourcesBtn')?.addEventListener('click', async () => {
      await loadSources();
      renderSourcesModalList();
      document.getElementById('rdSourcesModal')?.classList.remove('hidden');
    });

    root.querySelectorAll('[data-rd-src]').forEach(btn => {
      btn.addEventListener('click', async () => {
        state.filterStatus = 'all';
        state.filterSourceId = btn.dataset.rdSrc === '' ? null : Number(btn.dataset.rdSrc);
        await loadArticles();
        renderListView();
      });
    });
    root.querySelectorAll('[data-rd-status]').forEach(btn => {
      btn.addEventListener('click', async () => {
        state.filterSourceId = null;
        const target = btn.dataset.rdStatus;
        state.filterStatus = state.filterStatus === target ? 'all' : target;
        await loadArticles();
        renderListView();
      });
    });
    let searchTimer = null;
    document.getElementById('rdSearchInput')?.addEventListener('input', (e) => {
      clearTimeout(searchTimer);
      state.searchQ = e.target.value;
      searchTimer = setTimeout(async () => {
        await loadArticles();
        renderListView();
      }, 280);
    });
    root.querySelectorAll('[data-rd-open]').forEach(card => {
      card.addEventListener('click', (e) => {
        if (e.target.closest('[data-rd-del-art]')) return;
        openArticle(Number(card.dataset.rdOpen));
      });
    });
    root.querySelectorAll('[data-rd-del-art]').forEach(btn => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (!confirm('确认删除这篇文章及其翻译缓存？')) return;
        await apiJson(`/api/articles/${btn.dataset.rdDelArt}`, { method: 'DELETE' });
        await Promise.all([loadSources(), loadArticles()]);
        renderListView();
      });
    });
  }

  // ─────────── Open & Render Article View ───────────
  function stopPrePoll() {
    if (state.prePollTimer) {
      clearInterval(state.prePollTimer);
      state.prePollTimer = null;
    }
  }

  function startPrePoll(articleId) {
    stopPrePoll();
    state.prePollTimer = setInterval(async () => {
      if (!state.article || state.article.id !== articleId || state.mode !== 'article') {
        stopPrePoll();
        return;
      }
      try {
        // M2: sync newly pre-translated paragraphs into memory silently (NOT auto-shown)
        const st = await apiJson(`/api/articles/${articleId}/translations`);
        if (st.title_zh && state.article) {
          state.article.title_zh = st.title_zh;
        }
        const tmap = st.translations || {};
        for (const p of state.article.paragraphs || []) {
          const z = tmap[String(p.para_idx)];
          if (z && !p.translation_zh) {
            p.translation_zh = z;
            // If user already clicked this paragraph and it's showing shimmer, fill it in
            if (state.openParas.has(p.para_idx) || state.showAllZh) {
              const slot = rootEl()?.querySelector(`[data-para-idx="${p.para_idx}"] .rd-para-zh-slot`);
              if (slot) slot.innerHTML = `<div class="rd-para-zh">${esc(z)}</div>`;
            }
          }
        }
        state.article.translated_count = st.translated;
        state.article.translatable_count = st.total;
        updatePrePill(st);
        if (!st.running) {
          stopPrePoll();
        }
      } catch (_) {
        stopPrePoll();
      }
    }, 2400);
  }

  function updatePrePill(st) {
    const el = document.getElementById('rdPrePill');
    if (!el || !st) return;
    if (st.total > 0 && st.translated >= st.total) {
      el.className = 'rd-pre-pill is-done';
      el.innerHTML = `✓ 译文就绪 ${st.translated}/${st.total}`;
    } else if (st.running) {
      el.className = 'rd-pre-pill';
      el.innerHTML = `<span class="rd-dot-pulse"></span>预译 ${st.translated}/${st.total}`;
    } else {
      el.className = 'rd-pre-pill';
      el.innerHTML = `已译 ${st.translated}/${st.total}`;
    }
  }

  async function openArticle(articleId) {
    stopPrePoll();
    closeSheet();
    state.mode = 'article';
    state.openParas = new Set();
    state.showTitleZh = false;
    state.showAllZh = false;
    const root = rootEl();
    root.innerHTML = `<div class="py-16 text-center text-sm ph-ink-3">正在加载文章...</div>`;
    try {
      const art = await apiJson(`/api/articles/${articleId}?prefetch=1`);
      state.article = art;
      state.favWords = new Set((art.favorite_words || []).map(normWord));
      state.lookedWords = new Set((art.lookups || []).map(l => normWord(l.surface_word)));
      renderArticleView();
      if (art.pretranslate && (art.pretranslate.running || art.translated_count < art.translatable_count)) {
        startPrePoll(articleId);
      }
      window.scrollTo({ top: 0, behavior: 'instant' });
    } catch (e) {
      toast(`加载文章失败：${e.message}`);
      state.mode = 'list';
      renderListView();
    }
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
  }

  function attachScrollTracker(articleId) {
    detachScrollTracker();
    state.lastSavedPara = state.article?.read_progress_para || 0;
    const onScroll = () => {
      const fill = document.getElementById('rdProgressFill');
      const docH = document.documentElement.scrollHeight - window.innerHeight;
      if (fill) {
        const pct = docH > 0 ? Math.min(100, Math.max(0, (window.scrollY / docH) * 100)) : 0;
        fill.style.width = `${pct.toFixed(1)}%`;
      }
      clearTimeout(state.progressTimer);
      state.progressTimer = setTimeout(() => {
        if (!state.article || state.article.id !== articleId || state.mode !== 'article') return;
        const paras = rootEl()?.querySelectorAll('[data-para-idx]');
        if (!paras || !paras.length) return;
        let currentIdx = 0;
        for (const el of paras) {
          const rect = el.getBoundingClientRect();
          if (rect.top <= 180) currentIdx = Number(el.dataset.paraIdx);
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

  function stopSpeaking() {
    if (state.activeAudio) {
      try { state.activeAudio.pause(); } catch (_) {}
      state.activeAudio = null;
    }
    state.activeSpeakQueue = null;
    if (state.activeSpeakBtn) {
      state.activeSpeakBtn.textContent = '🔊 朗读';
      state.activeSpeakBtn = null;
    }
  }

  async function backToList() {
    if (state.article) {
      fetch(`/api/articles/${state.article.id}/pretranslate/stop`, { method: 'POST' }).catch(() => {});
    }
    stopPrePoll();
    stopSpeaking();
    detachScrollTracker();
    closeSheet();
    state.mode = 'list';
    state.article = null;
    await Promise.all([loadSources(), loadArticles()]);
    renderListView();
  }

  function renderArticleView() {
    const art = state.article;
    const root = rootEl();
    if (!art || !root) return;
    const mins = Math.max(1, Math.round((art.word_count || 0) / 160));
    const isManual = String(art.url || '').startsWith('manual://');

    const parasHtml = (art.paragraphs || []).map(p => {
      if (p.block_type === 'image') return '';
      const isOpen = state.showAllZh || state.openParas.has(p.para_idx);
      const bcls = p.block_type === 'h2' ? 'rd-para-h2' : (p.block_type === 'quote' ? 'rd-para-quote' : '');
      const zhHtml = isOpen
        ? (p.translation_zh
            ? `<div class="rd-para-zh">${esc(p.translation_zh)}</div>`
            : `<div class="rd-para-zh is-loading"><span class="rd-shimmer"></span></div>`)
        : '';
      return `
        <div class="rd-para ${bcls} ${isOpen ? 'is-open' : ''}" data-para-idx="${p.para_idx}">
          <div class="rd-para-es">${renderTokenizedText(p.content_es)}</div>
          <div class="rd-para-zh-slot">${zhHtml}</div>
          <div class="rd-para-actions">
            <button type="button" class="rd-mini-btn" data-para-speak="${p.para_idx}" title="朗读本段">🔊 朗读</button>
            <button type="button" class="rd-mini-btn" data-para-toggle="${p.para_idx}">${isOpen ? '收起' : '译'}</button>
          </div>
        </div>
      `;
    }).join('');

    const pre = art.pretranslate || { running: false, translated: art.translated_count || 0, total: art.translatable_count || 0 };
    const preDone = pre.total > 0 && pre.translated >= pre.total;

    root.innerHTML = `
      <div class="rd-shell" style="--rd-font-size:${state.fontSize}rem;">
        <div class="rd-toolbar">
          <div class="max-w-[700px] mx-auto flex items-center justify-between gap-2">
            <button type="button" id="rdBackBtn" class="ph-btn px-2.5 py-1.5 rounded-lg text-xs font-semibold">← 返回</button>
            <div class="flex items-center gap-1.5 flex-wrap justify-end">
              <span id="rdPrePill" class="rd-pre-pill ${preDone ? 'is-done' : ''}">
                ${preDone ? `✓ 译文就绪 ${pre.translated}/${pre.total}` : (pre.running ? `<span class="rd-dot-pulse"></span>预译 ${pre.translated}/${pre.total}` : `已译 ${pre.translated}/${pre.total}`)}
              </span>
              <button type="button" id="rdFsDown" class="ph-btn px-2 py-1 rounded-lg text-[11px] font-mono" title="缩小字号">A-</button>
              <button type="button" id="rdFsUp" class="ph-btn px-2 py-1 rounded-lg text-[11px] font-mono" title="放大字号">A+</button>
              <button type="button" id="rdToggleAllZh" class="ph-btn px-2.5 py-1 rounded-lg text-[11px] font-semibold">${state.showAllZh ? '隐藏全译' : '显示全译'}</button>
              <button type="button" id="rdMarkReadBtn" class="ph-btn px-2.5 py-1 rounded-lg text-[11px] font-semibold">${art.is_read ? '已读' : '标为已读'}</button>
            </div>
          </div>
          <div class="rd-progress-track"><div id="rdProgressFill" class="rd-progress-fill"></div></div>
        </div>

        <article class="rd-paper pb-16">
          <header class="mb-5 space-y-2.5">
            <div class="flex flex-wrap items-center gap-2 text-xs ph-ink-3">
              <span class="font-semibold px-2 py-0.5 rounded-full" style="background:var(--accent-soft);color:var(--accent);">${esc(art.source_name)}</span>
              ${art.published_at ? `<span>${fmtTime(art.published_at)}</span>` : ''}
              <span>· 约 ${mins} 分钟</span>
              ${!isManual ? `<a href="${esc(art.url)}" target="_blank" rel="noopener noreferrer" class="underline hover:opacity-80">原文 ↗</a>` : ''}
            </div>
            <h1 id="rdHeadline" class="rd-headline">${esc(art.title)}</h1>
            <div id="rdHeadlineZh" class="${state.showTitleZh && art.title_zh ? 'rd-headline-zh' : 'hidden'}">${esc(art.title_zh || '')}</div>
            ${art.author ? `<div class="text-xs ph-ink-3">${esc(art.author)}</div>` : ''}
            ${art.cover_image_url ? `<img class="rd-hero-cover" src="/api/articles/${art.id}/cover" loading="lazy" alt="" onerror="this.style.display='none'">` : ''}
            <div class="rd-stats-strip">
              <span>总词数 <strong>${art.word_count || 0}</strong></span>
              <span>去重 <strong>${art.unique_word_count || 0}</strong></span>
              <span>生词本出现 <strong class="ph-accent-text">${art.fav_hit_count || 0}</strong></span>
              <span>本篇已查 <strong id="rdLookupStat">${art.lookup_count || 0}</strong></span>
            </div>
            ${!art.is_read && art.read_progress_para > 1 ? `
              <div class="rd-resume-bar">
                <span>上次读到第 <strong>${art.read_progress_para + 1}</strong> 段</span>
                <button type="button" id="rdResumeBtn" class="ph-btn-accent px-2.5 py-1 rounded-lg text-[11px] font-semibold">继续阅读</button>
              </div>` : ''}
            ${art.fetch_mode === 'summary_only' ? `<div class="text-xs text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-950/30 border border-amber-200 dark:border-amber-800 rounded-xl px-3 py-2">本源仅抓到摘要，可点击「原文 ↗」阅读完整报道，或复制到「导入 → 粘贴文本」。</div>` : ''}
            <div class="rd-tip-bar">
              <span><strong>单击段落</strong> 展开/收起中文</span>
              <span><strong>长按单词</strong> 查词根 · 英语同源词 · 语境义</span>
              <span class="hidden md:inline">桌面快捷：<strong>双击</strong> / <strong>Alt+点击</strong> 单词</span>
            </div>
          </header>

          <div id="rdParasWrap">${parasHtml}</div>
        </article>
      </div>
    `;

    document.getElementById('rdBackBtn').addEventListener('click', backToList);
    document.getElementById('rdResumeBtn')?.addEventListener('click', () => {
      const target = rootEl()?.querySelector(`[data-para-idx="${art.read_progress_para}"]`);
      if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
    document.getElementById('rdFsDown').addEventListener('click', () => setFontSize(-0.08));
    document.getElementById('rdFsUp').addEventListener('click', () => setFontSize(0.08));
    document.getElementById('rdMarkReadBtn').addEventListener('click', async () => {
      const next = !art.is_read;
      await apiJson(`/api/articles/${art.id}`, { method: 'PATCH', body: JSON.stringify({ is_read: next }) });
      art.is_read = next ? 1 : 0;
      document.getElementById('rdMarkReadBtn').textContent = next ? '已读' : '标为已读';
      toast(next ? '已标记为已读' : '已取消已读');
    });
    document.getElementById('rdToggleAllZh').addEventListener('click', async () => {
      state.showAllZh = !state.showAllZh;
      const btn = document.getElementById('rdToggleAllZh');
      btn.textContent = state.showAllZh ? '隐藏全译' : '显示全译';
      if (state.showAllZh) {
        // Refresh latest pre-translated text from DB before displaying
        const fresh = await apiJson(`/api/articles/${art.id}?prefetch=1`);
        state.article = fresh;
        renderArticleView();
        // Trigger missing ones that aren't open yet
        for (const p of fresh.paragraphs || []) {
          if (p.block_type !== 'image' && !p.translation_zh) {
            fetchParagraphTranslation(p.para_idx, false);
          }
        }
      } else {
        state.openParas.clear();
        renderArticleView();
      }
    });

    // Click headline to toggle Chinese title
    document.getElementById('rdHeadline').addEventListener('click', async () => {
      state.showTitleZh = !state.showTitleZh;
      const box = document.getElementById('rdHeadlineZh');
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
        art.title_zh = res.title_zh;
        box.textContent = res.title_zh;
      } catch (e) {
        box.textContent = `翻译失败：${e.message}`;
      }
    });

    bindParagraphGestures();
    attachScrollTracker(art.id);
  }

  function setFontSize(delta) {
    state.fontSize = Math.min(1.55, Math.max(0.95, Math.round((state.fontSize + delta) * 100) / 100));
    localStorage.setItem('ph_rd_fs', String(state.fontSize));
    const sh = rootEl().querySelector('.rd-shell');
    if (sh) sh.style.setProperty('--rd-font-size', `${state.fontSize}rem`);
  }

  // ─────────── Paragraph translation toggle ───────────
  async function toggleParagraph(paraIdx) {
    const art = state.article;
    if (!art) return;
    const paraEl = rootEl().querySelector(`[data-para-idx="${paraIdx}"]`);
    const slot = paraEl?.querySelector('.rd-para-zh-slot');
    const toggleBtn = paraEl?.querySelector(`[data-para-toggle="${paraIdx}"]`);
    const para = (art.paragraphs || []).find(p => p.para_idx === paraIdx);
    if (!paraEl || !slot || !para) return;

    if (state.openParas.has(paraIdx)) {
      state.openParas.delete(paraIdx);
      paraEl.classList.remove('is-open');
      slot.innerHTML = '';
      if (toggleBtn) toggleBtn.textContent = '译';
      return;
    }

    state.openParas.add(paraIdx);
    paraEl.classList.add('is-open');
    if (toggleBtn) toggleBtn.textContent = '收起';

    if (para.translation_zh) {
      slot.innerHTML = `<div class="rd-para-zh">${esc(para.translation_zh)}</div>`;
      return;
    }

    slot.innerHTML = `<div class="rd-para-zh is-loading"><span class="rd-shimmer"></span></div>`;
    await fetchParagraphTranslation(paraIdx, true);
  }

  async function fetchParagraphTranslation(paraIdx, updateUi = true) {
    const art = state.article;
    if (!art) return;
    const para = (art.paragraphs || []).find(p => p.para_idx === paraIdx);
    if (!para) return;
    try {
      const res = await apiJson(`/api/articles/${art.id}/paragraphs/${paraIdx}/translate`, { method: 'POST' });
      para.translation_zh = res.translation_zh;
      if (state.article && state.article.id === art.id) {
        const paraEl = rootEl().querySelector(`[data-para-idx="${paraIdx}"]`);
        const slot = paraEl?.querySelector('.rd-para-zh-slot');
        if (slot && (state.openParas.has(paraIdx) || state.showAllZh || updateUi)) {
          slot.innerHTML = `<div class="rd-para-zh">${esc(res.translation_zh)}</div>`;
        }
      }
    } catch (e) {
      const paraEl = rootEl().querySelector(`[data-para-idx="${paraIdx}"]`);
      const slot = paraEl?.querySelector('.rd-para-zh-slot');
      if (slot && (state.openParas.has(paraIdx) || state.showAllZh)) {
        slot.innerHTML = `<div class="rd-para-zh text-red-600">翻译失败：${esc(e.message)}（再点一次重试）</div>`;
      }
    }
  }

  // ─────────── Speak paragraph (chunks long text <= 220 chars, with stop toggle) ───────────
  function speakParagraph(text, btn) {
    if (state.activeSpeakBtn === btn && state.activeAudio) {
      stopSpeaking();
      return;
    }
    stopSpeaking();
    const clean = String(text || '').trim();
    if (!clean) return;
    const accent = api().getAccent ? api().getAccent() : 'es-ES';
    const sentences = (clean.match(/[^.!?]+[.!?]*/g) || [clean]).map(s => s.trim()).filter(Boolean);
    const chunks = [];
    let cur = '';
    for (const s of sentences) {
      if ((cur + ' ' + s).trim().length <= 220) {
        cur = (cur + ' ' + s).trim();
      } else {
        if (cur) chunks.push(cur);
        cur = s.slice(0, 220);
      }
    }
    if (cur) chunks.push(cur);
    let idx = 0;
    state.activeSpeakBtn = btn;
    if (btn) btn.textContent = '⏹ 停止';
    const playNext = () => {
      if (state.activeSpeakBtn !== btn || idx >= chunks.length) {
        stopSpeaking();
        return;
      }
      const u = `/api/tts?text=${encodeURIComponent(chunks[idx++])}&accent=${encodeURIComponent(accent)}`;
      const audio = new Audio(u);
      state.activeAudio = audio;
      audio.onended = playNext;
      audio.onerror = () => stopSpeaking();
      audio.play().catch(() => stopSpeaking());
    };
    playNext();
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
    let longPressFired = false;
    let moved = false;
    let suppressNextClick = false;

    const clearTimers = () => {
      if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; }
      if (visualTimer) { clearTimeout(visualTimer); visualTimer = null; }
      if (pressingWordEl) { pressingWordEl.classList.remove('is-pressing'); pressingWordEl = null; }
    };

    wrap.addEventListener('pointerdown', (e) => {
      if (e.button !== undefined && e.button !== 0) return;
      if (e.target.closest('.rd-mini-btn') || e.target.closest('.rd-para-zh')) return;
      const paraEl = e.target.closest('.rd-para');
      if (!paraEl) return;

      clearTimers();
      startX = e.clientX;
      startY = e.clientY;
      moved = false;
      longPressFired = false;
      pressingParaIdx = Number(paraEl.dataset.paraIdx);

      const wordEl = e.target.closest('.rd-word');
      if (wordEl) {
        pressingWordEl = wordEl;
        visualTimer = setTimeout(() => {
          if (pressingWordEl && !moved) pressingWordEl.classList.add('is-pressing');
        }, PRESS_VISUAL_MS);
        pressTimer = setTimeout(() => {
          if (moved || !wordEl) return;
          longPressFired = true;
          suppressNextClick = true;
          wordEl.classList.remove('is-pressing');
          if (navigator.vibrate) {
            try { navigator.vibrate(12); } catch (_) {}
          }
          openWordLookup(wordEl, pressingParaIdx);
          // Safety reset so click suppression never lingers
          setTimeout(() => { suppressNextClick = false; }, 500);
        }, LONG_PRESS_MS);
      }
    });

    wrap.addEventListener('pointermove', (e) => {
      if (!pressTimer && !visualTimer) return;
      if (Math.hypot(e.clientX - startX, e.clientY - startY) > MOVE_CANCEL_PX) {
        moved = true;
        clearTimers();
      }
    });

    wrap.addEventListener('pointerup', () => clearTimers());
    wrap.addEventListener('pointercancel', () => clearTimers());

    // Suppress native long-press menu only on words
    wrap.addEventListener('contextmenu', (e) => {
      if (e.target.closest('.rd-word')) e.preventDefault();
    });

    // Click handler (short tap paragraph => toggle translation; Alt+click word => instant lookup)
    wrap.addEventListener('click', (e) => {
      const speakBtn = e.target.closest('[data-para-speak]');
      if (speakBtn) {
        e.stopPropagation();
        const idx = Number(speakBtn.dataset.paraSpeak);
        const p = (state.article?.paragraphs || []).find(x => x.para_idx === idx);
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

      if (suppressNextClick || longPressFired) {
        suppressNextClick = false;
        longPressFired = false;
        e.preventDefault();
        return;
      }
      if (moved) return;

      const wordEl = e.target.closest('.rd-word');
      if (e.altKey && wordEl) {
        const paraEl = wordEl.closest('.rd-para');
        if (paraEl) {
          openWordLookup(wordEl, Number(paraEl.dataset.paraIdx));
          return;
        }
      }

      const paraEl = e.target.closest('.rd-para');
      if (paraEl) toggleParagraph(Number(paraEl.dataset.paraIdx));
    });

    // Desktop shortcut: double-click word for instant lookup
    wrap.addEventListener('dblclick', (e) => {
      const wordEl = e.target.closest('.rd-word');
      const paraEl = e.target.closest('.rd-para');
      if (!wordEl || !paraEl) return;
      e.stopPropagation();
      suppressNextClick = true;
      setTimeout(() => { suppressNextClick = false; }, 350);
      openWordLookup(wordEl, Number(paraEl.dataset.paraIdx));
    });
  }

  // ─────────── Contextual Word Lookup Sheet ───────────
  function closeSheet() {
    state.sheetOpen = false;
    if (state.sheetAbort) { state.sheetAbort.abort(); state.sheetAbort = null; }
    if (state.selectedWordEl) { state.selectedWordEl.classList.remove('is-selected'); state.selectedWordEl = null; }
    document.getElementById('rdSheet')?.classList.remove('is-open');
    document.getElementById('rdSheetBackdrop')?.classList.remove('is-open');
  }

  async function openWordLookup(wordEl, paraIdx) {
    const art = state.article;
    if (!art) return;
    const surface = (wordEl.dataset.w || '').trim();
    if (!surface) return;
    const para = (art.paragraphs || []).find(p => p.para_idx === paraIdx);
    const sentence = extractContextSentence(para?.content_es || '', surface);

    if (state.selectedWordEl) state.selectedWordEl.classList.remove('is-selected');
    state.selectedWordEl = wordEl;
    wordEl.classList.add('is-selected');
    wordEl.classList.add('is-looked');
    state.lookedWords.add(normWord(surface));
    const statEl = document.getElementById('rdLookupStat');
    if (statEl) statEl.textContent = String(state.lookedWords.size);

    if (state.sheetAbort) state.sheetAbort.abort();
    const ctrl = new AbortController();
    state.sheetAbort = ctrl;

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
    };
    state.sheetOpen = true;
    document.getElementById('rdSheet').classList.add('is-open');
    document.getElementById('rdSheetBackdrop').classList.add('is-open');
    renderSheet();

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
        buf += dec.decode(value, { stream: true });
        let sep;
        while ((sep = buf.indexOf('\n\n')) !== -1) {
          const chunk = buf.slice(0, sep);
          buf = buf.slice(sep + 2);
          handleLookupSseChunk(chunk);
        }
      }
      if (state.lookup) {
        state.lookup.loading = false;
        renderSheet();
      }
    } catch (e) {
      if (e.name === 'AbortError') return;
      if (state.lookup) {
        state.lookup.loading = false;
        state.lookup.error = e.message;
        renderSheet();
      }
    }
  }

  function handleLookupSseChunk(chunk) {
    if (!state.lookup) return;
    let ev = 'message';
    let dataLines = [];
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
    } else if (ev === 'partial' && payload.delta) {
      const dl = payload.delta;
      state.lookup.core = { ...(state.lookup.core || {}), ...dl };
      state.lookup.deep = { ...(state.lookup.deep || {}), ...dl };
      if (dl.word) state.lookup.lemma = dl.word;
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
    } else if (ev === 'error') {
      state.lookup.error = payload.detail || '解析失败';
    } else if (ev === 'done') {
      state.lookup.loading = false;
      if (payload.lemma_word) state.lookup.lemma = payload.lemma_word;
    }
    renderSheet();
  }

  function renderSheet() {
    const body = document.getElementById('rdSheetBody');
    const lk = state.lookup;
    if (!body || !lk) return;

    const d = lk.data || {};
    const c = lk.core || {};
    const dp = lk.deep || {};
    const init = lk.init || {};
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

    body.innerHTML = `
      <div class="space-y-4">
        <!-- Header -->
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0">
            <div class="flex items-center flex-wrap gap-2">
              <h2 class="font-serif text-2xl font-bold ph-ink leading-tight">${esc(wordDisplay)}</h2>
              ${cefr ? `<span class="text-[10px] font-mono font-bold px-1.5 py-0.5 rounded-md" style="background:var(--accent-soft);color:var(--accent);">${esc(cefr)}</span>` : ''}
              ${pos ? `<span class="text-[11px] font-mono ph-ink-3">${esc(pos)}</span>` : ''}
            </div>
            ${isInflected || inflectionNote ? `<div class="text-[11px] ph-ink-2 mt-0.5">文中词形 <span class="font-mono font-semibold">${esc(lk.surface)}</span>${inflectionNote ? ` · ${esc(inflectionNote)}` : ''}</div>` : ''}
            ${phonetic || syllables ? `<div class="text-xs font-mono ph-ink-3 mt-0.5">${esc(phonetic)}${syllables ? ` · ${esc(syllables)}` : ''}</div>` : ''}
          </div>
          <div class="flex items-center gap-1 flex-shrink-0">
            <button type="button" id="rdShSpeak" class="ph-btn w-9 h-9 rounded-xl flex items-center justify-center" title="发音">🔊</button>
            <button type="button" id="rdShFav" class="ph-btn px-2.5 h-9 rounded-xl text-xs font-semibold ${lk.isFav ? 'ph-accent-text' : ''}" title="加入生词本">${lk.isFav ? '★ 已收藏' : '☆ 收藏'}</button>
            <button type="button" id="rdShClose" class="ph-btn-ghost w-8 h-8 rounded-lg flex items-center justify-center" title="关闭">✕</button>
          </div>
        </div>

        ${lk.error ? `<div class="text-xs text-red-600 bg-red-50 dark:bg-red-950/30 rounded-xl px-3 py-2">${esc(lk.error)}</div>` : ''}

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
        ` : (lk.loading && lk.sentence ? `<div class="rd-ctx-box text-xs ph-ink-3">正在结合原句分析语境义...</div>` : '')}

        <!-- Core Chinese Definitions -->
        <div class="space-y-1.5">
          <div class="text-[11px] font-semibold ph-ink-3">核心释义</div>
          ${defs.length
            ? defs.map(it => `<div class="text-sm ph-ink leading-relaxed">• <span class="font-medium">${esc(it.meaning)}</span>${it.context ? ` <span class="text-xs ph-ink-3">（${esc(it.context)}）</span>` : ''}</div>`).join('')
            : (lk.loading ? '<div class="rd-shimmer"></div>' : '<div class="text-xs ph-ink-3">暂无释义</div>')}
        </div>

        <!-- Etymology & Roots -->
        <div class="space-y-2 pt-2 border-t" style="border-color:var(--border);">
          <div class="text-[11px] font-semibold ph-ink-3">词源与词根拆解</div>
          ${etym ? `
            ${rootPartsHtml ? `<div class="flex flex-wrap items-center gap-1.5">${rootPartsHtml}</div>` : ''}
            ${etym.origin ? `<p class="text-xs ph-ink-2 leading-relaxed">${esc(etym.origin)}</p>` : ''}
            ${etym.memory_tip ? `<div class="text-xs ph-accent-text font-medium">💡 ${esc(etym.memory_tip)}</div>` : ''}
          ` : (lk.loading ? '<div class="rd-shimmer" style="width:82%;"></div>' : '<div class="text-xs ph-ink-3">暂无词根数据</div>')}
        </div>

        <!-- English Cognates -->
        <div class="space-y-2 pt-2 border-t" style="border-color:var(--border);">
          <div class="text-[11px] font-semibold ph-ink-3">同词根英文同源词</div>
          ${cogs.length
            ? `<div class="space-y-1.5">${cogs.map(cg => `
                <div class="rd-cog-card">
                  <div class="flex items-baseline gap-2">
                    <span class="font-mono text-sm font-bold ph-ink">${esc(cg.english_word)}</span>
                    <span class="text-xs ph-ink-2">${esc(cg.meaning_zh || '')}</span>
                  </div>
                  ${cg.relation ? `<div class="text-[11px] ph-ink-3 mt-0.5 leading-snug">${esc(cg.relation)}</div>` : ''}
                </div>`).join('')}</div>`
            : (lk.loading ? '<div class="rd-shimmer" style="width:65%;"></div>' : '<div class="text-xs ph-ink-3">无明显真实同源英语词</div>')}
        </div>

        ${ffs.length ? `
          <div class="space-y-1.5">
            ${ffs.map(f => `<div class="rd-ff-box text-xs"><strong class="text-amber-700 dark:text-amber-400">⚠ 假朋友 ${esc(f.english_word)}</strong>：<span class="ph-ink-2">${esc(f.warning || '')}</span></div>`).join('')}
          </div>
        ` : ''}

        ${fam.length ? `
          <div class="space-y-1.5 pt-2 border-t" style="border-color:var(--border);">
            <div class="text-[11px] font-semibold ph-ink-3">同词根西语词族</div>
            <div class="flex flex-wrap gap-1.5">
              ${fam.map(f => `<button type="button" data-rd-jump-word="${esc(f.word)}" class="px-2 py-1 rounded-lg border text-xs hover:opacity-80 cursor-pointer" style="border-color:var(--border);background:var(--bg);"><span class="font-semibold ph-ink">${esc(f.word)}</span> <span class="ph-ink-3">${esc(f.meaning || '')}</span></button>`).join('')}
            </div>
          </div>
        ` : ''}

        <!-- Footer Actions -->
        <div class="flex flex-wrap gap-2 pt-3 border-t" style="border-color:var(--border);">
          <button type="button" id="rdShOpenDict" class="ph-btn-accent flex-1 py-2 rounded-xl text-xs font-semibold">完整词条（变位表）</button>
          ${lk.sentence ? `<button type="button" id="rdShCopySent" class="ph-btn px-3 py-2 rounded-xl text-xs font-semibold">复制原句</button>` : ''}
        </div>
      </div>
    `;

    document.getElementById('rdShClose')?.addEventListener('click', closeSheet);
    document.getElementById('rdShSpeak')?.addEventListener('click', (e) => {
      if (api().speakWord) api().speakWord(wordDisplay, 0.92, e.currentTarget);
    });
    document.getElementById('rdShFav')?.addEventListener('click', async () => {
      const para = (state.article?.paragraphs || []).find(p => p.para_idx === lk.paraIdx);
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
        renderSheet();
        // Refresh subtle fav underline in DOM
        rootEl().querySelectorAll(`.rd-word`).forEach(sp => {
          sp.classList.toggle('is-fav', state.favWords.has(normWord(sp.dataset.w)));
        });
      } catch (e) {
        toast(`操作失败：${e.message}`);
      }
    });
    document.getElementById('rdShOpenDict')?.addEventListener('click', () => {
      closeSheet();
      if (api().openDictWord) api().openDictWord(wordDisplay);
    });
    document.getElementById('rdShCopySent')?.addEventListener('click', () => {
      if (api().copyText) api().copyText(lk.sentence, '原句');
    });
    body.querySelectorAll('[data-rd-jump-word]').forEach(b => {
      b.addEventListener('click', () => {
        closeSheet();
        if (api().openDictWord) api().openDictWord(b.dataset.rdJumpWord);
      });
    });
  }

  // ─────────── Public lifecycle hooks ───────────
  window.PalabraReader = {
    async onEnter() {
      ensureOverlays();
      if (state.mode === 'article' && state.article) {
        renderArticleView();
        if (state.article.translated_count < state.article.translatable_count) {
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
        renderListView();
      } catch (e) {
        toast(`加载阅读列表失败：${e.message}`);
      }
    },
    onLeave() {
      stopPrePoll();
      stopSpeaking();
      detachScrollTracker();
      closeSheet();
    },
    handleBack() {
      if (state.sheetOpen) { closeSheet(); return true; }
      const imp = document.getElementById('rdImportModal');
      if (imp && !imp.classList.contains('hidden')) { imp.classList.add('hidden'); return true; }
      const src = document.getElementById('rdSourcesModal');
      if (src && !src.classList.contains('hidden')) { src.classList.add('hidden'); return true; }
      if (state.mode === 'article') { backToList(); return true; }
      return false;
    },
  };
})();
