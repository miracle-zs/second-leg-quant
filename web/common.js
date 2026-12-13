(function (global) {
  'use strict';

  let activeTvLayoutId = '';
  let tvConfigStatus = 'idle';
  let configPromise = null;
  const boundTvLinks = typeof WeakSet === 'function' ? new WeakSet() : null;
  const TV_INTERVAL_MAP = Object.freeze({
    '1m': '1',
    '5m': '5',
    '15m': '15',
    '1h': '60',
    '4h': '240',
    '1d': '1D',
  });
  const CHINESE_TV_MAP = Object.freeze({
    '龙虾USDT': 'BINANCE:LONGXIAUSDT.P',
    '哈基米USDT': 'BINANCE:HAJIMIUSDT.P',
    '我踏马来了USDT': 'BINANCE:WOTAMALAILIAOUSDT.P',
    '币安人生USDT': 'BINANCE:BIANRENSHENGUSDT.P',
    '牛来USDT': 'BINANCE:NIULAIUSDT.P',
  });
  const FORBIDDEN_CONFIG_KEYS = new Set(['__proto__', 'constructor', 'prototype']);

  let activeChineseTvMap = Object.freeze({ ...CHINESE_TV_MAP });

  function mergeChineseTvMap(overrideMap) {
    const merged = { ...CHINESE_TV_MAP };
    if (overrideMap && typeof overrideMap === 'object' && !Array.isArray(overrideMap)) {
      for (const [rawKey, rawVal] of Object.entries(overrideMap)) {
        if (FORBIDDEN_CONFIG_KEYS.has(rawKey)) continue;
        const key = typeof rawKey === 'string' ? rawKey.trim() : '';
        const val = typeof rawVal === 'string' ? rawVal.trim() : '';
        if (key && val && !FORBIDDEN_CONFIG_KEYS.has(key)) {
          merged[key] = val;
        }
      }
    }
    return Object.freeze(merged);
  }

  function buildConfigSnapshot(layoutId, chineseTvMap, rawData) {
    const snapshot = {};
    if (rawData && typeof rawData === 'object' && !Array.isArray(rawData)) {
      for (const [k, v] of Object.entries(rawData)) {
        if (FORBIDDEN_CONFIG_KEYS.has(k)) continue;
        if (k === 'tradingview_layout_id' || k === 'chinese_tv_map') continue;
        if (v === null || typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
          snapshot[k] = v;
        } else if (Array.isArray(v) && v.every((item) => typeof item === 'string')) {
          snapshot[k] = Object.freeze(v.map((item) => item.trim()).filter(Boolean));
        }
      }
    }
    snapshot.tradingview_layout_id = layoutId || '';
    snapshot.chinese_tv_map = chineseTvMap;
    return Object.freeze(snapshot);
  }

  let activeConfig = buildConfigSnapshot(activeTvLayoutId, activeChineseTvMap, null);

  function escapeHtml(val) {
    if (val === null || val === undefined) return '';
    return String(val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function isFiniteNum(val) {
    if (typeof val === 'number') return Number.isFinite(val);
    if (typeof val === 'string') {
      return val.trim() !== '' && Number.isFinite(Number(val));
    }
    return false;
  }

  function formatCryptoPrice(val, opts) {
    if (!isFiniteNum(val)) return '--';
    const num = Number(val);
    const options = opts || {};
    if (options.positiveOnly && num <= 0) return '--';
    const absV = Math.abs(num);
    const dec4Threshold = options.dec4Threshold !== undefined ? options.dec4Threshold : 0.01;
    let baseDec = 8;
    if (absV >= 100) baseDec = 2;
    else if (absV >= dec4Threshold) baseDec = 4;
    else if (absV >= 0.0001) baseDec = 6;
    if (isFiniteNum(options.refDiff)) {
      const absDiff = Math.abs(Number(options.refDiff));
      if (absDiff > 0 && absDiff < Math.pow(10, -baseDec)) {
        baseDec = Math.min(8, baseDec + 2);
      }
    }
    if (options.useGrouping && absV >= 100) {
      return num.toLocaleString('en-US', {
        minimumFractionDigits: baseDec,
        maximumFractionDigits: baseDec,
      });
    }
    return num.toFixed(baseDec);
  }

  function getExtArrowSvg(extraClass) {
    const cls = typeof extraClass === 'string' && extraClass.trim()
      ? `w-2.5 h-2.5 ${escapeHtml(extraClass.trim())} shrink-0`
      : 'w-2.5 h-2.5 shrink-0';
    return `<svg class="${cls}" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M3.5 8.5L8.5 3.5M8.5 3.5H4.5M8.5 3.5V7.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }

  const EXT_ARROW_SVG = getExtArrowSvg();
  const KLINE_ICON_SVG = '<svg class="w-3 h-3" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4.5 2.5v2.5m0 5v3.5M3 5h3v5H3V5zm6.5-1.5v2m0 6v2M8 5.5h3v6H8v-6z" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  function debounce(fn, delayMs) {
    if (typeof fn !== 'function') {
      throw new TypeError('debounce requires a function');
    }
    const wait = typeof delayMs === 'number' && Number.isFinite(delayMs) && delayMs >= 0 ? delayMs : 0;
    let timerId = null;
    function debounced(...args) {
      if (timerId !== null) {
        clearTimeout(timerId);
      }
      timerId = setTimeout(() => {
        timerId = null;
        fn.apply(this, args);
      }, wait);
    }
    debounced.cancel = () => {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    };
    return debounced;
  }

  function syncAriaSort(rootElOrHeaders, activeColumn, sortAsc) {
    if (!rootElOrHeaders) return;
    let headers = null;
    if (typeof rootElOrHeaders.querySelectorAll === 'function') {
      headers = rootElOrHeaders.querySelectorAll('th.sortable');
    } else if (typeof rootElOrHeaders.forEach === 'function') {
      headers = rootElOrHeaders;
    } else if (typeof rootElOrHeaders[Symbol.iterator] === 'function') {
      headers = Array.from(rootElOrHeaders);
    }
    if (!headers || typeof headers.forEach !== 'function') return;
    headers.forEach((th) => {
      if (!th || typeof th.getAttribute !== 'function') return;
      const col = (th.dataset && th.dataset.sort) || (typeof th.getAttribute === 'function' ? th.getAttribute('data-sort') : null);
      if (activeColumn && col === activeColumn) {
        if (typeof th.setAttribute === 'function') {
          th.setAttribute('aria-sort', sortAsc ? 'ascending' : 'descending');
        }
      } else if (typeof th.removeAttribute === 'function') {
        th.removeAttribute('aria-sort');
      }
    });
  }

  function bindSortButtons(rootEl, onSort) {
    if (typeof onSort !== 'function') {
      throw new TypeError('bindSortButtons requires an onSort callback');
    }
    if (!rootEl) {
      return { syncAria: () => {} };
    }
    const supportsInvokerCommands = typeof global.HTMLButtonElement !== 'undefined' && 'commandForElement' in global.HTMLButtonElement.prototype;
    if (supportsInvokerCommands) {
      const alreadyBound = Boolean(rootEl.dataset && rootEl.dataset.sortBound === 'true');
      if (!alreadyBound) {
        if (rootEl.dataset) rootEl.dataset.sortBound = 'true';
        if (typeof rootEl.addEventListener === 'function') {
          rootEl.addEventListener('command', (e) => {
            if (e && e.command === '--sort' && e.source && typeof e.source.closest === 'function') {
              const th = e.source.closest('th.sortable');
              if (th) onSort(th);
            }
          });
        }
      }
    } else {
      const headers = typeof rootEl.querySelectorAll === 'function' ? rootEl.querySelectorAll('th.sortable') : [];
      if (headers && typeof headers.forEach === 'function') {
        headers.forEach((th) => {
          if (!th) return;
          if (th.dataset && th.dataset.sortBound === 'true') return;
          if (th.dataset) th.dataset.sortBound = 'true';
          const btn = typeof th.querySelector === 'function' ? th.querySelector('button[command="--sort"]') : null;
          const target = btn || th;
          if (target && typeof target.addEventListener === 'function') {
            target.addEventListener('click', () => onSort(th));
          }
        });
      }
    }
    return {
      syncAria(activeColumn, sortAsc) {
        syncAriaSort(rootEl, activeColumn, sortAsc);
      },
    };
  }

  function formatSignedPct(val, decimalsOrOpts) {
    if (!isFiniteNum(val)) return '--';
    const num = Number(val);
    const opts = typeof decimalsOrOpts === 'object' && decimalsOrOpts !== null
      ? decimalsOrOpts
      : { decimals: decimalsOrOpts };
    const decimals = opts.decimals !== undefined ? opts.decimals : 2;
    const signed = opts.signed !== undefined ? opts.signed : true;
    const plusOnZero = opts.plusOnZero !== undefined ? opts.plusOnZero : false;
    let fixed = num.toFixed(decimals);
    const isZeroDisplay = Number(fixed) === 0;
    if (isZeroDisplay && fixed.startsWith('-')) {
      fixed = (0).toFixed(decimals);
    }
    const prefix = signed && ((num > 0 && !isZeroDisplay) || (plusOnZero && isZeroDisplay)) ? '+' : '';
    return prefix + fixed + '%';
  }

  function getTvSymbol(symbol) {
    if (typeof symbol !== 'string' || !symbol.trim()) {
      throw new Error('getTvSymbol requires a non-empty symbol string');
    }
    const sym = symbol.trim();
    if (sym.includes(':')) return sym;
    if (Object.prototype.hasOwnProperty.call(activeChineseTvMap, sym)) {
      return activeChineseTvMap[sym];
    }
    return `BINANCE:${sym}.P`;
  }

  function getTvLayoutId() {
    if (!activeTvLayoutId) {
      throw new Error('TradingView layout ID has not been configured');
    }
    return activeTvLayoutId;
  }

  function getConfig() {
    return activeConfig;
  }

  function getConfigValue(key, fallback) {
    if (typeof key !== 'string' || !key || FORBIDDEN_CONFIG_KEYS.has(key)) {
      return fallback;
    }
    if (Object.prototype.hasOwnProperty.call(activeConfig, key)) {
      const val = activeConfig[key];
      return val !== undefined ? val : fallback;
    }
    return fallback;
  }

  function applyTvLayoutLinks() {
    if (typeof global.document === 'undefined' || typeof global.document.querySelectorAll !== 'function') {
      return;
    }
    const links = global.document.querySelectorAll('a[data-tv-layout-link]');
    if (!links || typeof links.forEach !== 'function') return;

    const baseUrl = activeTvLayoutId
      ? `https://cn.tradingview.com/chart/${encodeURIComponent(activeTvLayoutId)}/`
      : '';
    const pendingState = tvConfigStatus === 'unconfigured'
      ? 'unconfigured'
      : (tvConfigStatus === 'error' ? 'error' : 'loading');

    links.forEach((el) => {
      if (!el) return;
      const canGetAttr = typeof el.getAttribute === 'function';
      const canSetAttr = typeof el.setAttribute === 'function';
      const canRemoveAttr = typeof el.removeAttribute === 'function';

      if (canGetAttr && canSetAttr && !el.getAttribute('data-tv-default-title') && el.title) {
        el.setAttribute('data-tv-default-title', el.title);
      }

      if (typeof el.addEventListener === 'function' && (!boundTvLinks || !boundTvLinks.has(el))) {
        if (boundTvLinks) boundTvLinks.add(el);
        el.addEventListener('click', (e) => {
          if (!activeTvLayoutId) {
            if (e && typeof e.preventDefault === 'function') e.preventDefault();
            if (tvConfigStatus !== 'loading' && !configPromise) {
              ensureConfig().catch((err) => console.error('Failed to load /api/config:', err));
            }
          }
        });
      }

      if (activeTvLayoutId) {
        el.href = baseUrl;
        if (canRemoveAttr) {
          el.removeAttribute('data-tv-pending');
          el.removeAttribute('aria-disabled');
        }
        if (canGetAttr && el.getAttribute('data-tv-layout-title')) {
          el.title = `打开 TradingView 专属画线布局 (${activeTvLayoutId})`;
        } else if (canGetAttr && el.getAttribute('data-tv-default-title')) {
          el.title = el.getAttribute('data-tv-default-title');
        }
      } else {
        if (canSetAttr) {
          el.setAttribute('data-tv-pending', pendingState);
          el.setAttribute('aria-disabled', 'true');
        }
        if (pendingState === 'unconfigured') {
          el.title = 'TradingView 布局 ID (tradingview_layout_id) 未配置，暂不可跳转';
        } else if (pendingState === 'error') {
          el.title = 'TradingView 布局配置加载失败，点击重试加载';
        } else {
          el.title = '正在加载 TradingView 专属画线布局配置，请稍候…';
        }
      }
    });
  }

  function setTvLayoutId(layoutId) {
    if (typeof layoutId !== 'string' || !layoutId.trim()) {
      throw new Error('TradingView layout ID must be a non-empty string');
    }
    activeTvLayoutId = layoutId.trim();
    tvConfigStatus = 'ready';
    activeConfig = buildConfigSnapshot(activeTvLayoutId, activeChineseTvMap, activeConfig);
    applyTvLayoutLinks();
    return activeTvLayoutId;
  }

  function ensureConfig() {
    if (activeTvLayoutId) return Promise.resolve(activeTvLayoutId);
    if (
      typeof global.fetch !== 'function' ||
      typeof global.document === 'undefined' ||
      typeof global.document.querySelector !== 'function'
    ) {
      return Promise.resolve(activeTvLayoutId);
    }
    if (!configPromise) {
      tvConfigStatus = 'loading';
      applyTvLayoutLinks();
      configPromise = fetchJsonWithTimeout('api/config', { cache: 'no-store' }, 8000)
        .then(({ data }) => {
          if (!data || typeof data.tradingview_layout_id !== 'string' || !data.tradingview_layout_id.trim()) {
            tvConfigStatus = 'unconfigured';
            applyTvLayoutLinks();
            throw new Error('Invalid /api/config payload: missing tradingview_layout_id');
          }
          activeChineseTvMap = mergeChineseTvMap(data.chinese_tv_map);
          activeConfig = buildConfigSnapshot(data.tradingview_layout_id.trim(), activeChineseTvMap, data);
          return setTvLayoutId(data.tradingview_layout_id);
        })
        .catch((err) => {
          configPromise = null;
          if (tvConfigStatus !== 'unconfigured') {
            tvConfigStatus = 'error';
            applyTvLayoutLinks();
          }
          throw err;
        });
    }
    return configPromise;
  }

  function getTvUrl(symbol, layoutId, interval) {
    const tvSym = getTvSymbol(symbol);
    const lid = (typeof layoutId === 'string' && layoutId.trim()) ? layoutId.trim() : getTvLayoutId();
    let url = `https://cn.tradingview.com/chart/${encodeURIComponent(lid)}/?symbol=${encodeURIComponent(tvSym)}`;
    if (interval) {
      const tvInterval = TV_INTERVAL_MAP[interval] || interval;
      url += `&interval=${encodeURIComponent(tvInterval)}`;
    }
    return url;
  }

  async function fetchJsonWithTimeout(url, options, timeoutMs) {
    const opts = options ? { ...options } : {};
    const externalSignal = opts.signal;
    const ms = typeof timeoutMs === 'number' && timeoutMs > 0 ? timeoutMs : 12000;
    const controller = new AbortController();

    const onExternalAbort = () => {
      controller.abort(externalSignal.reason);
    };
    if (externalSignal) {
      if (externalSignal.aborted) {
        controller.abort(externalSignal.reason);
      } else {
        externalSignal.addEventListener('abort', onExternalAbort, { once: true });
      }
    }

    const timerId = setTimeout(() => {
      controller.abort(new DOMException('Request timeout', 'TimeoutError'));
    }, ms);

    opts.signal = controller.signal;
    try {
      const res = await fetch(url, opts);
      const etag = res.headers.get('ETag');
      if (res.status === 304) {
        return { status: 304, notModified: true, etag, data: null, text: '' };
      }
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const text = await res.text();
      const data = JSON.parse(text);
      return { status: res.status, notModified: false, etag, data, text };
    } finally {
      clearTimeout(timerId);
      if (externalSignal) {
        externalSignal.removeEventListener('abort', onExternalAbort);
      }
    }
  }

  function toBeijingDate(tsMs) {
    return new Date(tsMs + 8 * 3600 * 1000);
  }

  function pad2(n) {
    return String(n).padStart(2, '0');
  }

  function parseBeijingTimestamp(rawVal) {
    if (typeof rawVal === 'number') return rawVal;
    const trimmed = String(rawVal ?? '').trim();
    const parseTarget = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(trimmed)
      ? trimmed.replace(' ', 'T') + '+08:00'
      : trimmed;
    return Date.parse(parseTarget);
  }

  function formatBeijingTime(rawVal, opts) {
    const tsMs = parseBeijingTimestamp(rawVal);
    if (!Number.isFinite(tsMs)) {
      return typeof rawVal === 'string' && rawVal.trim() ? rawVal.trim() : '--';
    }
    const bj = toBeijingDate(tsMs);
    const options = opts || {};
    const fmt = options.format || 'datetime';
    const yyyy = bj.getUTCFullYear();
    const mm = pad2(bj.getUTCMonth() + 1);
    const dd = pad2(bj.getUTCDate());
    const hh = pad2(bj.getUTCHours());
    const mi = pad2(bj.getUTCMinutes());
    const ss = pad2(bj.getUTCSeconds());
    let base;
    if (fmt === 'time') {
      base = `${hh}:${mi}:${ss}`;
    } else if (fmt === 'mdhm') {
      base = `${mm}/${dd} ${hh}:${mi}`;
    } else if (fmt === 'md') {
      base = `${mm}/${dd}`;
    } else {
      base = `${yyyy}-${mm}-${dd} ${hh}:${mi}:${ss}`;
    }
    return options.suffix ? base + options.suffix : base;
  }

  function setIfChanged(el, prop, nextVal) {
    if (el && el[prop] !== nextVal) {
      el[prop] = nextVal;
    }
  }

  function focusSafely(el) {
    if (!el || typeof el.focus !== 'function' || el.isConnected === false) return;
    try {
      el.focus({ preventScroll: true });
    } catch (_err) {
      el.focus();
    }
  }

  function setButtonBusy(btn, busy, spinnerEl) {
    const isBusy = Boolean(busy);
    const iconEl = spinnerEl || (btn && typeof btn.querySelector === 'function' ? btn.querySelector('svg') : null);
    if (iconEl && iconEl.classList) {
      iconEl.classList.toggle('animate-spin', isBusy);
    }
    if (!btn) return;
    btn.disabled = isBusy;
    if (isBusy) {
      if (typeof btn.setAttribute === 'function') btn.setAttribute('aria-busy', 'true');
    } else if (typeof btn.removeAttribute === 'function') {
      btn.removeAttribute('aria-busy');
    }
    if (btn.classList) {
      btn.classList.toggle('opacity-75', isBusy);
    }
  }

  function updateStatusBadge(badgeEl, cache, nextState) {
    if (!badgeEl || !nextState) return false;
    const nextClass = nextState.className || '';
    const nextHtml = `<span class="w-1.5 h-1.5 rounded-full ${nextState.dotClass}" aria-hidden="true"></span><span>${escapeHtml(nextState.label)}</span>`;
    const hasTitle = Object.prototype.hasOwnProperty.call(nextState, 'title');
    if (hasTitle && badgeEl.title !== nextState.title) {
      badgeEl.title = nextState.title;
    }
    if (cache && cache.className === nextClass && cache.html === nextHtml) {
      return false;
    }
    if (cache) {
      cache.className = nextClass;
      cache.html = nextHtml;
    }
    badgeEl.className = nextClass;
    badgeEl.innerHTML = nextHtml;
    return true;
  }

  function createPollScheduler(callback, intervalMs) {
    if (typeof callback !== 'function') {
      throw new TypeError('createPollScheduler requires a callback function');
    }
    let timerId = null;
    function clear() {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    }
    function schedule() {
      clear();
      if (typeof global.document !== 'undefined' && global.document.hidden) return;
      timerId = setTimeout(() => {
        timerId = null;
        if (typeof global.document === 'undefined' || !global.document.hidden) {
          callback();
        }
      }, intervalMs);
      if (timerId && typeof timerId.unref === 'function') {
        timerId.unref();
      }
    }
    function isScheduled() {
      return timerId !== null;
    }
    return { schedule, clear, isScheduled };
  }

  let sharedToastTimer = null;

  function showToast(msg) {
    if (typeof global.document === 'undefined' || typeof global.document.getElementById !== 'function') {
      return;
    }
    let toast = global.document.getElementById('toast');
    let toastText = global.document.getElementById('toast-text');
    if ((!toast || !toastText) && global.document.body && typeof global.document.createElement === 'function') {
      toast = global.document.createElement('div');
      toast.id = 'toast';
      toast.setAttribute('role', 'status');
      toast.setAttribute('aria-live', 'polite');
      toast.className = 'fixed bottom-5 right-5 z-50 hidden max-w-[calc(100vw-2.5rem)] px-3.5 py-2 rounded-[5px] bg-[#151c27] border border-[#324055] text-[#f1f5f9] text-xs shadow-xl flex items-center gap-2';
      toastText = global.document.createElement('span');
      toastText.id = 'toast-text';
      toast.innerHTML = '<svg class="w-3.5 h-3.5 text-[#38d99f] shrink-0" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3.5 8.5L6.5 11.5L12.5 4.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
      toast.appendChild(toastText);
      global.document.body.appendChild(toast);
    }
    if (!toast || !toastText) return;
    if (sharedToastTimer !== null) {
      clearTimeout(sharedToastTimer);
      sharedToastTimer = null;
    }
    toastText.textContent = msg;
    if (toast.classList) toast.classList.remove('hidden');
    sharedToastTimer = setTimeout(() => {
      if (toast.classList) toast.classList.add('hidden');
      sharedToastTimer = null;
    }, 2000);
    if (sharedToastTimer && typeof sharedToastTimer.unref === 'function') {
      sharedToastTimer.unref();
    }
  }

  async function copyText(text, successMsg, notifyFn) {
    if (!text) return false;
    let ok = false;
    try {
      if (global.navigator && global.navigator.clipboard && typeof global.navigator.clipboard.writeText === 'function') {
        await global.navigator.clipboard.writeText(text);
        ok = true;
      }
    } catch (err) {
      console.warn('Clipboard write failed:', err);
    }
    const doc = global.document;
    if (!ok && doc && typeof doc.createElement === 'function' && typeof doc.execCommand === 'function') {
      let textarea = null;
      const prevActive = doc.activeElement;
      try {
        textarea = doc.createElement('textarea');
        textarea.value = text;
        textarea.setAttribute('readonly', '');
        textarea.style.position = 'fixed';
        textarea.style.top = '-9999px';
        textarea.style.left = '-9999px';
        textarea.style.opacity = '0';
        (doc.body || doc.documentElement).appendChild(textarea);
        textarea.focus();
        textarea.select();
        if (typeof textarea.setSelectionRange === 'function') {
          textarea.setSelectionRange(0, text.length);
        }
        ok = Boolean(doc.execCommand('copy'));
      } catch (fallbackErr) {
        console.warn('Fallback execCommand copy failed:', fallbackErr);
      } finally {
        if (textarea && textarea.parentNode) {
          textarea.parentNode.removeChild(textarea);
        }
        focusSafely(prevActive);
      }
    }
    const notifier = typeof notifyFn === 'function' ? notifyFn : showToast;
    notifier(ok ? successMsg : '复制失败，请手动选择复制');
    return ok;
  }

  function getPositionWatchKey(sym, side) {
    const clean = typeof sym === 'string' ? sym.trim().toUpperCase() : '';
    const normSide = typeof side === 'string' && side.trim().toUpperCase() === 'SHORT' ? 'SHORT' : 'LONG';
    return clean ? `${clean}:${normSide}` : '';
  }

  function buildPositionWatchButtonHtml(sym, side, watchEntry, fallbackEnabled) {
    const clean = typeof sym === 'string' ? sym.trim().toUpperCase() : '';
    const normSide = typeof side === 'string' && side.trim().toUpperCase() === 'SHORT' ? 'SHORT' : 'LONG';
    if (!clean) return '';
    const safeSym = escapeHtml(clean);
    const safeSide = escapeHtml(normSide);
    const enabled = watchEntry && typeof watchEntry.enabled === 'boolean'
      ? watchEntry.enabled
      : Boolean(fallbackEnabled);
    const dot = enabled
      ? '<span class="w-1.5 h-1.5 rounded-full bg-[#f0b429]" aria-hidden="true"></span>'
      : '';
    const label = enabled ? '1m止盈中' : '1m止盈';
    const crossHint = normSide === 'SHORT' ? 'EMA5 > EMA10 金叉' : 'EMA5 < EMA10 死叉';
    const trigNote = watchEntry && Number.isFinite(Number(watchEntry.triggered_at))
      ? `（上次触发 ${formatBeijingTime(Number(watchEntry.triggered_at))}）`
      : '';
    const title = `${enabled ? '点击关闭' : '点击开启'}：每分钟收盘检测 1m ${crossHint}即推止盈通知${trigNote}`;
    return `<button type="button" class="btn-toggle-1m-tp-watch watch-chip-btn shrink-0" data-sym="${safeSym}" data-side="${safeSide}" aria-pressed="${enabled ? 'true' : 'false'}" title="${escapeHtml(title)}">${dot}<span>${label}</span></button>`;
  }

  async function fetchPositionWatchMap(signal) {
    const res = await fetchJsonWithTimeout('api/position-watch', { cache: 'no-store', signal }, 8000);
    return res && res.data && res.data.watches && typeof res.data.watches === 'object' ? res.data.watches : {};
  }

  async function togglePosition1mWatch(btn, sym, side, onUpdated) {
    if (!btn || !sym || !side) return;
    const prevEnabled = btn.getAttribute('aria-pressed') === 'true';
    const nextEnabled = !prevEnabled;
    btn.disabled = true;
    try {
      const { data } = await fetchJsonWithTimeout(
        'api/position-watch',
        {
          method: 'POST',
          cache: 'no-store',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ symbol: sym, side, enabled: nextEnabled }),
        },
        8000
      );
      if (typeof onUpdated === 'function' && data && data.watches) {
        onUpdated(data.watches);
      }
      showToast(`${nextEnabled ? '已开启' : '已关闭'} ${sym} [${side}] 1m 交叉止盈提醒`);
    } catch (err) {
      console.error('Failed to toggle 1m take-profit watch:', err);
      const errMsg = err && err.message ? err.message : '操作失败';
      showToast(`1m 止盈开关切换失败: ${errMsg}`);
    } finally {
      btn.disabled = false;
    }
  }

  let activeTipBtn = null;
  let activeTipBubble = null;

  function closeInfoTip() {
    if (activeTipBtn) {
      activeTipBtn.setAttribute('aria-expanded', 'false');
      activeTipBtn = null;
    }
    if (activeTipBubble) {
      activeTipBubble.remove();
      activeTipBubble = null;
    }
  }

  function bindTouchFriendlyTooltips() {
    const doc = global.document;
    if (!doc || typeof doc.addEventListener !== 'function') return;
    doc.addEventListener('click', (e) => {
      const btn = e && e.target && typeof e.target.closest === 'function' ? e.target.closest('.info-tip-btn') : null;
      if (!btn) {
        if (activeTipBubble && e && e.target && typeof activeTipBubble.contains === 'function' && activeTipBubble.contains(e.target)) {
          return;
        }
        closeInfoTip();
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      const tipText = btn.getAttribute('data-tip') || btn.getAttribute('title') || '';
      if (!tipText) return;
      if (activeTipBtn === btn) {
        closeInfoTip();
        return;
      }
      closeInfoTip();
      if (!doc.body || typeof doc.createElement !== 'function' || typeof btn.getBoundingClientRect !== 'function') return;
      const bubble = doc.createElement('div');
      bubble.className = 'info-tip-bubble';
      bubble.setAttribute('role', 'tooltip');
      bubble.textContent = tipText;
      doc.body.appendChild(bubble);
      const rect = btn.getBoundingClientRect();
      const bRect = bubble.getBoundingClientRect();
      const vw = global.innerWidth || 1024;
      const vh = global.innerHeight || 768;
      let left = rect.left + rect.width / 2 - bRect.width / 2;
      left = Math.max(12, Math.min(vw - bRect.width - 12, left));
      let top = rect.bottom + 6;
      if (top + bRect.height > vh - 12) {
        top = Math.max(12, rect.top - bRect.height - 6);
      }
      bubble.style.left = `${Math.round(left)}px`;
      bubble.style.top = `${Math.round(top)}px`;
      btn.setAttribute('aria-expanded', 'true');
      activeTipBtn = btn;
      activeTipBubble = bubble;
    });
    doc.addEventListener('keydown', (e) => {
      if (e && e.key === 'Escape' && activeTipBubble) {
        closeInfoTip();
      }
    });
    if (typeof global.addEventListener === 'function') {
      global.addEventListener('scroll', closeInfoTip, true);
      global.addEventListener('resize', closeInfoTip);
    }
  }

  if (typeof global.document !== 'undefined' && typeof global.document.querySelector === 'function') {
    const syncLinks = () => {
      ensureConfig().catch((err) => console.error('Failed to load /api/config:', err));
      bindTouchFriendlyTooltips();
    };
    if (global.document.readyState === 'loading' && typeof global.document.addEventListener === 'function') {
      global.document.addEventListener('DOMContentLoaded', syncLinks);
    } else {
      syncLinks();
    }
  }

  global.SecondLegCommon = Object.freeze({
    TV_INTERVAL_MAP,
    CHINESE_TV_MAP,
    EXT_ARROW_SVG,
    KLINE_ICON_SVG,
    getExtArrowSvg,
    debounce,
    bindSortButtons,
    syncAriaSort,
    escapeHtml,
    isFiniteNum,
    formatCryptoPrice,
    formatSignedPct,
    getTvSymbol,
    getTvLayoutId,
    setTvLayoutId,
    getConfig,
    getConfigValue,
    ensureConfig,
    getTvUrl,
    fetchJsonWithTimeout,
    toBeijingDate,
    parseBeijingTimestamp,
    formatBeijingTime,
    setIfChanged,
    focusSafely,
    setButtonBusy,
    updateStatusBadge,
    createPollScheduler,
    showToast,
    copyText,
    getPositionWatchKey,
    buildPositionWatchButtonHtml,
    fetchPositionWatchMap,
    togglePosition1mWatch,
  });
})(window);
