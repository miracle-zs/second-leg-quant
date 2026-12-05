(function () {
  const Common = window.SecondLegCommon;
  const Render = window.SecondLegCandidatesRender;
  const KlineModal = window.SecondLegKlineModal;
  const {
    debounce,
    bindSortButtons,
    escapeHtml,
    isFiniteNum,
    getTvSymbol,
    ensureConfig,
    fetchJsonWithTimeout,
    formatBeijingTime,
    setIfChanged,
    focusSafely,
    setButtonBusy,
    updateStatusBadge,
    createPollScheduler,
    showToast,
    copyText: commonCopyText,
  } = Common;

  const {
    isValidFundingIntervalHours,
    classifyCandidate,
    getSortMetric,
    updateKpiCards: renderKpiCards,
    renderCockpitCards,
    renderWatchlistPositionSummary,
    syncCockpitCardPrice,
    renderTableRows,
    syncRowDom,
    applySortOrder: renderSortOrder,
    matchesCandidateFilter,
    syncRowSelection: renderRowSelection,
    applyLiveTickerToCandidate,
    syncEmptySearchState,
    collectNewlyEnteredResonance,
  } = Render;

  const ZONE_NAMES = {
    all: '全部核心标的',
    trend_long: '流畅多头区',
    trend_short: '流畅空头区',
    pullback: '回踩蓄势区',
    range: '震荡观望区',
  };
  const UI_STATE_KEY = 'slq_watchlist_ui_state_v4';
  const VALID_SORT_COLS = new Set(['price', 'chg', 'atr', 'smooth', 'vol', 'fr', 'duration']);
  const VALID_BAR_COUNTS = KlineModal ? KlineModal.VALID_BAR_COUNTS : new Set([60, 120, 168]);
  const POLL_INTERVAL_MS = 60000;
  const VERSION_CHECK_INTERVAL_MS = 30000;
  const VISIBILITY_COOLDOWN_MS = 5000;

  const CHECK_SVG = '<svg class="w-3 h-3" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M2.5 6.2L5 8.7L9.5 3.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  let candidatesState = [];
  let activePositionsList = null;
  const activePositionsBySym = new Map();
  const rowRefsBySym = new Map();
  const prevPriceBySym = new Map();
  const copyResetTimers = new WeakMap();

  let currentVersion = null;
  let lastEtag = null;
  let accountPositionsController = null;
  let currentZone = 'all';
  let searchQuery = '';
  let onlyFreshResonance = false;
  let onlyHealthyFunding = false;
  let selectedSymbol = null;
  let sortColumn = null;
  let sortAsc = true;
  let modalVisibleBars = 120;
  let hiddenOrderDirty = false;
  let hasLoadedSnapshotOnce = false;
  let prevRegimeMap = new Map();

  let pollController = null;
  let snapshotController = null;
  let versionController = null;
  let versionCheckInFlight = null;
  let countdownTimer = null;
  let pollingActive = false;
  let activeFetchId = 0;
  let activeSnapshotFetchId = 0;
  let lastSyncActivityAt = 0;
  const syncBadgeCache = { className: '', html: '' };
  let resizeRafId = null;
  let prefersReducedMotion = false;
  if (typeof window.matchMedia === 'function') {
    const reducedMotionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
    if (reducedMotionQuery) {
      prefersReducedMotion = Boolean(reducedMotionQuery.matches);
      if (typeof reducedMotionQuery.addEventListener === 'function') {
        reducedMotionQuery.addEventListener('change', (e) => {
          prefersReducedMotion = Boolean(e.matches);
        });
      }
    }
  }

  function saveUiState() {
    try {
      sessionStorage.setItem(
        UI_STATE_KEY,
        JSON.stringify({
          currentZone,
          searchQuery,
          onlyFreshResonance,
          onlyHealthyFunding,
          sortColumn,
          sortAsc,
          modalVisibleBars,
        })
      );
    } catch (err) {
      console.warn('Failed to save UI state to sessionStorage:', err);
    }
  }

  function restoreUiState() {
    let raw = null;
    try {
      raw = sessionStorage.getItem(UI_STATE_KEY);
    } catch (err) {
      console.warn('Failed to read UI state from sessionStorage:', err);
      return;
    }
    if (!raw) return;
    try {
      const saved = JSON.parse(raw);
      if (!saved || typeof saved !== 'object' || Array.isArray(saved)) {
        throw new Error('Unexpected UI state structure');
      }
      if (typeof saved.currentZone === 'string' && Object.hasOwn(ZONE_NAMES, saved.currentZone)) {
        currentZone = saved.currentZone;
      }
      if (typeof saved.searchQuery === 'string') searchQuery = saved.searchQuery;
      if (typeof saved.onlyFreshResonance === 'boolean') onlyFreshResonance = saved.onlyFreshResonance;
      if (typeof saved.onlyHealthyFunding === 'boolean') onlyHealthyFunding = saved.onlyHealthyFunding;
      if (typeof saved.sortColumn === 'string' && VALID_SORT_COLS.has(saved.sortColumn)) {
        sortColumn = saved.sortColumn;
        sortAsc = Boolean(saved.sortAsc);
      }
      if (VALID_BAR_COUNTS.has(Number(saved.modalVisibleBars))) {
        modalVisibleBars = Number(saved.modalVisibleBars);
      }
    } catch (err) {
      console.warn('Corrupt UI state in sessionStorage; clearing:', err);
      try {
        sessionStorage.removeItem(UI_STATE_KEY);
      } catch (_ignore) {
        /* noop */
      }
    }
  }

  const syncBtn = document.getElementById('btn-manual-sync');
  const syncStatusBadge = document.getElementById('sync-status-badge');
  const settleCountdownEl = document.getElementById('settle-countdown');
  const poolUpdatedEl = document.getElementById('pool-updated-time');
  const tickerSyncedEl = document.getElementById('ticker-synced-time');
  const countBadge = document.getElementById('pool-count-badge');
  const searchInput = document.getElementById('symbol-search-input');
  const freshFilterBtn = document.getElementById('btn-filter-fresh');
  const healthyFrFilterBtn = document.getElementById('btn-filter-healthy-fr');
  const resetBtn = document.getElementById('btn-reset-filter');
  const kpiCards = document.querySelectorAll('.zone-pill-btn, .kpi-card');
  const cockpitGrid = document.getElementById('watchlist-cockpit-grid');
  const positionsSummaryEl = document.getElementById('watchlist-positions-summary');
  const tableDetailsEl = document.getElementById('watchlist-table-details');
  const tableScrollEl = document.getElementById('candidates-table-scroll');
  const tableFooterEl = document.getElementById('candidates-table-footer');
  const candidatesTable = document.getElementById('candidates-table');
  const tableBody = document.getElementById('candidate-table-body');
  const sortStatusEl = document.getElementById('candidates-sort-status');
  const batchCopyBtn = document.getElementById('btn-batch-copy-tv');
  const batchCopyLabelEl = document.getElementById('btn-batch-copy-tv-label');
  const batchExportBtn = document.getElementById('btn-batch-export-tv');
  const batchExportLabelEl = document.getElementById('btn-batch-export-tv-label');
  const tvDrawer = document.getElementById('tv-drawer');
  const toggleDrawerBtn = document.getElementById('btn-toggle-drawer');
  const closeDrawerBtn = document.getElementById('btn-close-drawer');

  const kpiEls = {
    allCount: document.getElementById('kpi-all-count'),
    allSub: document.getElementById('kpi-all-sub'),
    allSample: document.getElementById('kpi-all-sample'),
    allBar: document.getElementById('kpi-all-bar'),
    longCount: document.getElementById('kpi-long-count'),
    longPct: document.getElementById('kpi-long-pct'),
    longSample: document.getElementById('kpi-long-sample'),
    longBar: document.getElementById('kpi-long-bar'),
    shortCount: document.getElementById('kpi-short-count'),
    shortPct: document.getElementById('kpi-short-pct'),
    shortSample: document.getElementById('kpi-short-sample'),
    shortBar: document.getElementById('kpi-short-bar'),
    pullbackCount: document.getElementById('kpi-pullback-count'),
    pullbackPct: document.getElementById('kpi-pullback-pct'),
    pullbackSample: document.getElementById('kpi-pullback-sample'),
    pullbackBar: document.getElementById('kpi-pullback-bar'),
    rangeCount: document.getElementById('kpi-range-count'),
    rangePct: document.getElementById('kpi-range-pct'),
    rangeSample: document.getElementById('kpi-range-sample'),
    rangeBar: document.getElementById('kpi-range-bar'),
  };

  let sortBinding = null;

  function syncSortAria() {
    if (sortBinding) sortBinding.syncAria(sortColumn, sortAsc);
  }

  function updateKpiCards(list) {
    return renderKpiCards(kpiEls, list);
  }

  function applySortOrder() {
    hiddenOrderDirty = renderSortOrder({
      tableBody,
      candidatesState,
      rowRefsBySym,
      sortColumn,
      sortAsc,
    });
  }

  function syncFilterToggleButtons() {
    if (freshFilterBtn) freshFilterBtn.setAttribute('aria-pressed', onlyFreshResonance ? 'true' : 'false');
    if (healthyFrFilterBtn) healthyFrFilterBtn.setAttribute('aria-pressed', onlyHealthyFunding ? 'true' : 'false');
  }

  function syncRowSelection(sym, opts) {
    return renderRowSelection(rowRefsBySym, sym, opts);
  }

  function matchesCurrentFilter(c) {
    return matchesCandidateFilter(c, { searchQuery, onlyFreshResonance, onlyHealthyFunding, currentZone });
  }

  function getVisibleCandidates() {
    return candidatesState.filter(matchesCurrentFilter);
  }

  function applyFilter({ forceSort = false } = {}) {
    const visibleList = [];
    let anyShownFromHidden = false;
    for (let i = 0; i < candidatesState.length; i += 1) {
      const c = candidatesState[i];
      const refs = rowRefsBySym.get(c.symbol);
      if (!refs || !refs.rowEl) continue;
      const shouldShow = matchesCurrentFilter(c);
      const wasHidden = refs.rowEl.style.display === 'none';
      const nextDisplay = shouldShow ? '' : 'none';
      if (refs.rowEl.style.display !== nextDisplay) {
        refs.rowEl.style.display = nextDisplay;
      }
      if (shouldShow) {
        if (wasHidden) anyShownFromHidden = true;
        if (refs.dirty) {
          syncRowDom(c, refs, { prefersReducedMotion });
        }
        visibleList.push(c);
        setIfChanged(refs.rankEl, 'textContent', String(visibleList.length));
      }
    }

    if (forceSort || (anyShownFromHidden && (sortColumn || hiddenOrderDirty))) {
      applySortOrder();
    }

    renderCockpitCards(cockpitGrid, visibleList, activePositionsBySym);

    const visibleCount = visibleList.length;
    setIfChanged(countBadge, 'textContent', `${visibleCount} / ${candidatesState.length} 标的`);
    setIfChanged(batchCopyLabelEl, 'textContent', `复制 TV 自选 (${visibleCount})`);
    setIfChanged(batchExportLabelEl, 'textContent', `导出 .txt (${visibleCount})`);

    syncEmptySearchState(document, visibleCount, candidatesState.length);
    if (selectedSymbol) {
      const selRef = rowRefsBySym.get(selectedSymbol);
      if (!selRef || !selRef.rowEl || selRef.rowEl.style.display === 'none') {
        selectedSymbol = null;
      }
    }
    syncRowSelection(selectedSymbol);
    return visibleCount;
  }

  function switchZone(zone, opts) {
    kpiCards.forEach((card) => {
      const isSelected = card.getAttribute('data-zone') === zone;
      card.classList.toggle('active', isSelected);
      card.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
    });
    currentZone = zone;
    saveUiState();
    applyFilter(opts);
  }

  function getVisibleTvSymbols() {
    return getVisibleCandidates().map((c) => getTvSymbol(c.symbol));
  }

  async function copyText(text, successMsg) {
    return commonCopyText(text, successMsg, showToast);
  }

  function updateSettleCountdown() {
    const timerEl = settleCountdownEl || document.getElementById('settle-countdown');
    if (!timerEl) return;
    const now = new Date();
    const nextHour = new Date(now);
    nextHour.setUTCHours(now.getUTCHours() + 1, 0, 0, 0);
    const diffMs = nextHour - now;
    const mins = Math.floor(diffMs / 60000);
    const secs = Math.floor((diffMs % 60000) / 1000);
    setIfChanged(timerEl, 'textContent', `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`);
    if (timerEl.classList && typeof timerEl.classList.toggle === 'function') {
      timerEl.classList.toggle('settle-urgent', mins < 5);
    }
  }

  function updateSyncStatusBadge(level, label) {
    if (level === 'warn') {
      updateStatusBadge(syncStatusBadge, syncBadgeCache, {
        className: 'w-full px-2 py-0.5 font-sans font-medium bg-[#f0b429]/[0.12] text-[#f5c451] inline-flex items-center gap-1.5',
        dotClass: 'bg-[#f0b429]',
        label,
      });
    } else {
      updateStatusBadge(syncStatusBadge, syncBadgeCache, {
        className: 'w-full px-2 py-0.5 font-sans font-medium bg-[#22c58b]/10 text-[#38d99f] inline-flex items-center gap-1.5',
        dotClass: 'bg-[#22c58b]',
        label,
      });
    }
  }

  function notifyRegimeTransitions(list) {
    const { currentSet, entered } = collectNewlyEnteredResonance(list, prevRegimeMap, hasLoadedSnapshotOnce);
    if (entered.length > 0) {
      showToast(`趋势切换: ${entered.slice(0, 3).join('、')}`);
    }
    prevRegimeMap = currentSet;
    hasLoadedSnapshotOnce = true;
    return entered;
  }

  const pollScheduler = createPollScheduler(() => {
    if (pollingActive) syncBinancePool();
  }, POLL_INTERVAL_MS);

  const versionScheduler = createPollScheduler(async () => {
    if (!pollingActive) return;
    await checkSnapshotVersion();
    if (pollingActive && !document.hidden && !versionScheduler.isScheduled()) {
      versionScheduler.schedule();
    }
  }, VERSION_CHECK_INTERVAL_MS);

  async function syncActivePositionsForCockpit() {
    if (accountPositionsController) accountPositionsController.abort();
    const controller = new AbortController();
    accountPositionsController = controller;
    try {
      const { data } = await fetchJsonWithTimeout(
        'api/account',
        { cache: 'no-store', signal: controller.signal },
        8000
      );
      if (controller.signal.aborted) return;
      const list = data && Array.isArray(data.active_positions) ? data.active_positions : [];
      activePositionsList = list;
      activePositionsBySym.clear();
      list.forEach((pos) => {
        if (!pos || typeof pos.symbol !== 'string') return;
        const sym = pos.symbol.trim();
        if (!sym) return;
        const bucket = activePositionsBySym.get(sym) || [];
        bucket.push(pos);
        activePositionsBySym.set(sym, bucket);
      });
      renderWatchlistPositionSummary(positionsSummaryEl, activePositionsList);
      if (candidatesState.length > 0) {
        renderCockpitCards(cockpitGrid, getVisibleCandidates(), activePositionsBySym);
      }
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      console.warn('Cockpit active positions sync skipped:', err);
      if (activePositionsList === null) {
        renderWatchlistPositionSummary(positionsSummaryEl, null);
      }
    } finally {
      if (accountPositionsController === controller) {
        accountPositionsController = null;
      }
    }
  }

  async function syncBinancePool({ manual = false } = {}) {
    pollScheduler.clear();
    if (!candidatesState.length) {
      return loadCandidateSnapshot({ force: true, manual });
    }
    if (pollController) pollController.abort();
    pollController = new AbortController();
    const fetchId = ++activeFetchId;
    const signal = pollController.signal;

    setButtonBusy(syncBtn, true);

    try {
      const [tickerRes, premiumRes] = await Promise.all([
        fetchJsonWithTimeout('api/binance/ticker24hr', { signal }, 12000),
        fetchJsonWithTimeout('api/binance/premiumIndex', { signal }, 12000),
      ]);
      if (fetchId !== activeFetchId) return;

      const tickers = tickerRes.data;
      const premiums = premiumRes.data;
      if (!Array.isArray(tickers) || !Array.isArray(premiums)) {
        throw new Error('Invalid Binance ticker24hr/premiumIndex payload');
      }

      const tickMap = new Map();
      tickers.forEach((t) => {
        if (t && typeof t.symbol === 'string' && rowRefsBySym.has(t.symbol)) tickMap.set(t.symbol, t);
      });
      const premMap = new Map();
      premiums.forEach((p) => {
        if (p && typeof p.symbol === 'string' && rowRefsBySym.has(p.symbol)) premMap.set(p.symbol, p);
      });

      let sortMetricChanged = false;
      const flashBudget = { count: 0 };

      candidatesState.forEach((c) => {
        const sym = c.symbol;
        const refs = rowRefsBySym.get(sym);
        const t = tickMap.get(sym);
        const pr = premMap.get(sym);
        const prevSortVal = sortColumn ? getSortMetric(c, sortColumn) : NaN;
        const oldPrice = applyLiveTickerToCandidate(c, t, pr, prevPriceBySym);
        if (sortColumn && !sortMetricChanged) {
          const nextSortVal = getSortMetric(c, sortColumn);
          if (Number.isFinite(prevSortVal) !== Number.isFinite(nextSortVal) || prevSortVal !== nextSortVal) {
            sortMetricChanged = true;
          }
        }
        syncCockpitCardPrice(cockpitGrid, c, {
          animatePrice: true,
          prevPrice: oldPrice,
          prefersReducedMotion,
        });
        const isRowHidden = Boolean(refs && refs.rowEl && refs.rowEl.style.display === 'none');
        if (refs) {
          if (isRowHidden) {
            refs.dirty = true;
          } else {
            syncRowDom(c, refs, {
              animatePrice: true,
              prevPrice: oldPrice,
              flashBudget,
              prefersReducedMotion,
            });
          }
        }
      });

      lastSyncActivityAt = Date.now();
      if (tickerSyncedEl) {
        const syncedStr = formatBeijingTime(lastSyncActivityAt, { format: 'time' });
        setIfChanged(tickerSyncedEl, 'textContent', `行情: ${syncedStr}`);
      }
      updateSyncStatusBadge('ok', '币安 60s 轮询');
      updateKpiCards(candidatesState);
      if (sortColumn && sortMetricChanged) applySortOrder();
      syncActivePositionsForCockpit();
      if (manual) showToast(`已同步最新行情 (${candidatesState.length} 标的)`);
    } catch (e) {
      if (e.name !== 'AbortError') {
        console.warn('Binance pool sync error:', e);
        updateSyncStatusBadge('warn', '币安轮询异常');
        if (manual) showToast(`行情刷新失败: ${e.message || '网络异常'}`);
      }
    } finally {
      if (fetchId === activeFetchId) {
        setButtonBusy(syncBtn, false);
        if (pollingActive) pollScheduler.schedule();
      }
    }
  }

  async function loadCandidateSnapshot({ force = false, manual = false } = {}) {
    if (snapshotController) snapshotController.abort();
    const controller = new AbortController();
    snapshotController = controller;
    const fetchId = ++activeSnapshotFetchId;
    const headers = {};
    if (!force && lastEtag) headers['If-None-Match'] = lastEtag;

    setButtonBusy(syncBtn, true);
    let handedOffToSync = false;

    try {
      const [, { notModified, etag, data: payload }] = await Promise.all([
        ensureConfig(),
        fetchJsonWithTimeout(
          'api/candidates',
          { cache: 'no-store', headers, signal: controller.signal },
          12000
        ),
      ]);
      if (fetchId !== activeSnapshotFetchId) return false;
      if (notModified) return false;
      if (etag) lastEtag = etag;
      if (!payload || !Array.isArray(payload.candidates) || typeof payload.updated_at !== 'string' || !payload.updated_at.trim()) {
        throw new Error('Invalid /api/candidates payload');
      }

      currentVersion = payload.updated_at;
      lastSyncActivityAt = Date.now();
      if (poolUpdatedEl) {
        const fullBeijing = formatBeijingTime(currentVersion, { suffix: ' (北京时间)' });
        const shortUpdated = fullBeijing.replace(/^\d{4}-/, '');
        setIfChanged(poolUpdatedEl, 'textContent', `快照: ${shortUpdated}`);
        setIfChanged(poolUpdatedEl, 'title', `观察池扫描时间: ${fullBeijing}`);
      }

      const optionalNumericFields = [
        'price',
        'high_24h',
        'low_24h',
        'price_chg_24h',
        'volume_24h_usd',
        'open_interest',
        'open_interest_usd',
        'funding_interval_hours',
        'funding_rate_pct',
        'funding_rate_4h_pct',
        'atr_1h',
        'atr_1h_pct',
        'atr_15m_pct',
        'atr_activation_pct',
        'atr_lock_pct',
        'adx_1h',
        'er_1h',
        'wick_ratio_1h',
        'smoothness_score',
        'regime_duration_hours',
      ];
      candidatesState = payload.candidates.map((raw, idx) => {
        if (!raw || typeof raw !== 'object' || typeof raw.symbol !== 'string' || !raw.symbol.trim()) {
          throw new Error(`Invalid candidate entry at index ${idx}: missing symbol`);
        }
        for (const field of optionalNumericFields) {
          const val = raw[field];
          if (val !== undefined && val !== null && !isFiniteNum(val)) {
            throw new Error(`Invalid numeric field ${field} for ${raw.symbol}`);
          }
        }
        const copy = { ...raw, symbol: raw.symbol.trim(), originalOrder: idx };
        if (copy.funding_interval_hours !== undefined && copy.funding_interval_hours !== null && !isValidFundingIntervalHours(copy.funding_interval_hours)) {
          copy.funding_interval_hours = null;
          copy.funding_rate_4h_pct = null;
        }
        classifyCandidate(copy);
        if (isFiniteNum(copy.price)) prevPriceBySym.set(copy.symbol, copy.price);
        return copy;
      });

      renderTableRows(tableBody, candidatesState, rowRefsBySym);
      updateKpiCards(candidatesState);
      applyFilter();
      if (sortColumn) applySortOrder();
      notifyRegimeTransitions(candidatesState);
      updateTableScrollMaxHeight();
      if (pollingActive) versionScheduler.schedule();
      if (candidatesState.length > 0) {
        handedOffToSync = true;
        syncBinancePool({ manual });
      } else {
        updateSyncStatusBadge('ok', '币安 60s 轮询');
        if (pollingActive) pollScheduler.schedule();
      }
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      if (fetchId !== activeSnapshotFetchId) return false;
      console.error('Failed to load watchlist snapshot:', err);
      if (candidatesState.length > 0) {
        updateSyncStatusBadge('warn', '快照更新异常');
        showToast('快照更新失败，已保留当前数据');
      } else {
        if (poolUpdatedEl) poolUpdatedEl.textContent = '快照加载失败';
        if (tableBody) {
          tableBody.innerHTML = `<tr><td colspan="11" class="py-14 text-center font-sans text-xs"><div class="text-[#f8717e]">观察池读取失败 (${escapeHtml(err.message)})，请检查后台 API 服务是否在线。</div><button type="button" id="btn-retry-candidates" class="retry-candidates-btn px-3 py-1.5 bg-[#151c27] hover:bg-[#1d2736] text-[#f1f5f9] rounded-[4px] border border-[#324055] text-xs font-medium inline-flex items-center transition-colors">立即重试</button></td></tr>`;
        }
      }
      return false;
    } finally {
      if (snapshotController === controller) snapshotController = null;
      if (fetchId === activeSnapshotFetchId && !handedOffToSync) setButtonBusy(syncBtn, false);
    }
  }

  function checkSnapshotVersion() {
    if (document.hidden) return Promise.resolve(false);
    if (versionCheckInFlight) return versionCheckInFlight;
    const controller = new AbortController();
    versionController = controller;

    versionCheckInFlight = (async () => {
      try {
        const { data } = await fetchJsonWithTimeout(
          'api/candidate-version',
          { cache: 'no-store', signal: controller.signal },
          8000
        );
        if (!data || typeof data.updated_at !== 'string' || !data.updated_at.trim()) {
          throw new Error('Invalid /api/candidate-version payload');
        }
        if (data.updated_at !== currentVersion) {
          return await loadCandidateSnapshot({ force: true });
        }
        return false;
      } catch (err) {
        if (err && err.name === 'AbortError') return false;
        console.warn('Candidate version check failed:', err);
        return false;
      } finally {
        if (versionController === controller) versionController = null;
        versionCheckInFlight = null;
      }
    })();
    return versionCheckInFlight;
  }

  function startPolling() {
    stopPolling();
    pollingActive = true;
    pollScheduler.schedule();
    versionScheduler.schedule();
  }

  function stopPolling() {
    pollingActive = false;
    pollScheduler.clear();
    versionScheduler.clear();
  }

  function triggerHeaderSort(th) {
    if (!th) return;
    const col = th.getAttribute('data-sort');
    if (!col) return;
    const defaultAsc = col === 'fr';
    if (sortColumn !== col) {
      sortColumn = col;
      sortAsc = defaultAsc;
    } else if (sortAsc === defaultAsc) {
      sortAsc = !defaultAsc;
    } else {
      sortColumn = null;
      sortAsc = true;
    }
    syncSortAria();
    saveUiState();
    applySortOrder();
  }

  const debouncedApplyFilter = debounce(() => {
    applyFilter();
  }, 120);

  function resetFiltersToDefault() {
    debouncedApplyFilter.cancel();
    if (searchInput) searchInput.value = '';
    searchQuery = '';
    onlyFreshResonance = false;
    onlyHealthyFunding = false;
    selectedSymbol = null;
    syncFilterToggleButtons();
    sortColumn = null;
    sortAsc = true;
    syncSortAria();
    switchZone('all', { forceSort: true });
    if (sortStatusEl) {
      sortStatusEl.textContent = `已重置为全部核心标的，当前显示 ${getVisibleCandidates().length} 个标的`;
    }
  }

  [
    [freshFilterBtn, () => { onlyFreshResonance = !onlyFreshResonance; }],
    [healthyFrFilterBtn, () => { onlyHealthyFunding = !onlyHealthyFunding; }],
  ].forEach(([btn, flip]) => {
    if (!btn) return;
    btn.addEventListener('click', () => {
      flip();
      syncFilterToggleButtons();
      saveUiState();
      applyFilter();
    });
  });

  kpiCards.forEach((card) => {
    card.addEventListener('click', () => {
      switchZone(card.getAttribute('data-zone') || 'all');
    });
    card.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        switchZone(card.getAttribute('data-zone') || 'all');
      }
    });
  });

  if (resetBtn) resetBtn.addEventListener('click', resetFiltersToDefault);
  if (searchInput) {
    searchInput.addEventListener('input', (e) => {
      searchQuery = e.target.value;
      saveUiState();
      debouncedApplyFilter();
    });
  }

  if (batchCopyBtn) {
    batchCopyBtn.addEventListener('click', async () => {
      const symbols = getVisibleTvSymbols();
      if (!symbols.length) {
        showToast('当前筛选下无可见标的');
        return;
      }
      await copyText(symbols.join(', '), `已复制 ${symbols.length} 个标的为 TV 自选格式`);
    });
  }

  if (batchExportBtn) {
    batchExportBtn.addEventListener('click', () => {
      const symbols = getVisibleTvSymbols();
      if (!symbols.length) {
        showToast('当前筛选下无可见标的');
        return;
      }
      const blob = new Blob([symbols.join('\n')], { type: 'text/plain;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `TV_Watchlist_${currentZone}_${symbols.length}.txt`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showToast(`已导出 ${symbols.length} 个标的 .txt 自选文件`);
    });
  }

  sortBinding = bindSortButtons(candidatesTable || document, triggerHeaderSort);

  function openCandidateChartModal(sym, tvSym, triggerEl, requestedInterval) {
    if (!KlineModal) return;
    selectedSymbol = sym;
    syncRowSelection(sym);
    const visible = getVisibleCandidates();
    const idx = visible.findIndex((c) => c.symbol === sym);
    if (typeof KlineModal.setNavMeta === 'function') {
      KlineModal.setNavMeta(idx, visible.length);
    }
    const candidate = candidatesState.find((c) => c.symbol === sym) || null;
    KlineModal.open(
      sym,
      tvSym,
      triggerEl,
      candidate ? { type: 'candidate', candidate } : undefined,
      requestedInterval ? { interval: requestedInterval } : undefined
    );
  }

  function openPositionChartModal(sym, tvSym, side, triggerEl) {
    if (!KlineModal) return;
    const symList = activePositionsBySym.get(sym) || [];
    const pos = symList.find((p) => String(p.side || '').toUpperCase() === String(side || '').toUpperCase()) || symList[0] || null;
    if (!pos) {
      openCandidateChartModal(sym, tvSym, triggerEl, '1h');
      return;
    }
    const allPos = Array.isArray(activePositionsList) ? activePositionsList : [];
    const idx = allPos.indexOf(pos);
    if (typeof KlineModal.setNavMeta === 'function') {
      KlineModal.setNavMeta(idx >= 0 ? idx : 0, allPos.length);
    }
    KlineModal.open(sym, tvSym, triggerEl, { type: 'position', position: pos }, { interval: '1h' });
  }

  function navigateModalSymbol(delta) {
    if (!KlineModal || typeof KlineModal.getCurrentSymbol !== 'function') return;
    const visible = getVisibleCandidates();
    if (visible.length <= 1) return;
    const currentSym = KlineModal.getCurrentSymbol();
    const curIdx = visible.findIndex((c) => c.symbol === currentSym);
    const nextIdx = curIdx === -1 ? 0 : (curIdx + delta + visible.length) % visible.length;
    const nextItem = visible[nextIdx];
    openCandidateChartModal(nextItem.symbol, getTvSymbol(nextItem.symbol));
  }

  if (cockpitGrid) {
    cockpitGrid.addEventListener('click', (e) => {
      const posBtn = e.target.closest('.btn-preview-pos-kline');
      if (posBtn) {
        e.stopPropagation();
        const sym = posBtn.getAttribute('data-sym');
        const tvSym = posBtn.getAttribute('data-tv-sym');
        const side = posBtn.getAttribute('data-side');
        if (sym && tvSym) openPositionChartModal(sym, tvSym, side, posBtn);
        return;
      }
      const previewBtn = e.target.closest('.btn-preview-kline');
      if (!previewBtn) return;
      e.stopPropagation();
      const sym = previewBtn.getAttribute('data-sym');
      const tvSym = previewBtn.getAttribute('data-tv-sym');
      const interval = previewBtn.getAttribute('data-interval') || undefined;
      if (sym && tvSym) openCandidateChartModal(sym, tvSym, previewBtn, interval);
    });
  }

  if (tableBody) {
    tableBody.addEventListener('click', async (e) => {
      if (e.target.closest('#btn-retry-candidates')) {
        e.stopPropagation();
        loadCandidateSnapshot({ force: true, manual: true });
        return;
      }
      if (e.target.closest('#btn-empty-reset-filter')) {
        e.stopPropagation();
        resetFiltersToDefault();
        return;
      }
      const previewBtn = e.target.closest('.btn-preview-kline');
      if (previewBtn) {
        e.stopPropagation();
        const sym = previewBtn.getAttribute('data-sym');
        const tvSym = previewBtn.getAttribute('data-tv-sym');
        if (sym && tvSym) openCandidateChartModal(sym, tvSym, previewBtn);
        return;
      }
      const copyBtn = e.target.closest('.btn-copy-sym');
      if (copyBtn) {
        e.stopPropagation();
        const tvSym = copyBtn.getAttribute('data-copy');
        if (!tvSym) return;
        const label = copyBtn.getAttribute('data-label') || '复制';
        const ok = await copyText(tvSym, `已复制: ${tvSym}`);
        if (ok) {
          const prevTimer = copyResetTimers.get(copyBtn);
          if (prevTimer) clearTimeout(prevTimer);
          copyBtn.innerHTML = CHECK_SVG;
          copyBtn.classList.add('is-copied');
          const timerId = setTimeout(() => {
            copyBtn.textContent = label;
            copyBtn.classList.remove('is-copied');
            copyResetTimers.delete(copyBtn);
          }, 1200);
          copyResetTimers.set(copyBtn, timerId);
        }
        return;
      }
      if (e.target.closest('a, button')) return;
      const row = e.target.closest('tr.candidate-row');
      if (row) {
        const sym = row.getAttribute('data-sym');
        const tvSym = row.getAttribute('data-tv-sym');
        if (sym && tvSym) openCandidateChartModal(sym, tvSym, row.querySelector('.btn-preview-kline'));
      }
    });
  }

  function updateTableScrollMaxHeight() {
    if (!tableScrollEl || !tableScrollEl.style) return;
    const vw = typeof window.innerWidth === 'number' ? window.innerWidth : 0;
    const vh = typeof window.innerHeight === 'number' ? window.innerHeight : 0;
    if (vw < 1024 || vh <= 0 || typeof tableScrollEl.getBoundingClientRect !== 'function') {
      if (tableScrollEl.style.maxHeight !== '') tableScrollEl.style.maxHeight = '';
      return;
    }
    const rect = tableScrollEl.getBoundingClientRect();
    const footerEl = tableFooterEl || document.getElementById('candidates-table-footer');
    const footerHeight = footerEl && footerEl.offsetHeight > 0 ? footerEl.offsetHeight : 40;
    const available = Math.floor(vh - rect.top - footerHeight - 16);
    const nextMax = `${Math.max(240, available)}px`;
    if (tableScrollEl.style.maxHeight !== nextMax) tableScrollEl.style.maxHeight = nextMax;
  }

  function scheduleTableScrollResize() {
    if (typeof requestAnimationFrame !== 'function') {
      updateTableScrollMaxHeight();
      return;
    }
    if (resizeRafId !== null) return;
    resizeRafId = requestAnimationFrame(() => {
      resizeRafId = null;
      updateTableScrollMaxHeight();
    });
  }

  function setDrawerOpen(open, { restoreFocus = false } = {}) {
    if (!tvDrawer) return;
    const wasOpen = !tvDrawer.classList.contains('hidden');
    tvDrawer.classList.toggle('hidden', !open);
    if (toggleDrawerBtn) toggleDrawerBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (!open && wasOpen && restoreFocus) focusSafely(toggleDrawerBtn);
    updateTableScrollMaxHeight();
  }

  if (toggleDrawerBtn && tvDrawer) {
    toggleDrawerBtn.addEventListener('click', () => setDrawerOpen(tvDrawer.classList.contains('hidden')));
  }
  if (closeDrawerBtn && tvDrawer) {
    closeDrawerBtn.addEventListener('click', () => setDrawerOpen(false, { restoreFocus: true }));
  }

  document.addEventListener('keydown', (e) => {
    const activeEl = document.activeElement;
    const activeTag = activeEl ? activeEl.tagName : '';
    const isEditableActive = Boolean(
      activeEl && (activeTag === 'INPUT' || activeTag === 'TEXTAREA' || activeTag === 'SELECT' || activeEl.isContentEditable)
    );
    const hasModifier = Boolean(e.ctrlKey || e.metaKey || e.altKey);
    if (KlineModal && KlineModal.isOpen()) return;

    if (e.key === 'Escape') {
      if (tvDrawer && !tvDrawer.classList.contains('hidden')) {
        setDrawerOpen(false, { restoreFocus: true });
      } else if (searchInput && (searchInput.value || document.activeElement === searchInput)) {
        debouncedApplyFilter.cancel();
        searchInput.value = '';
        searchQuery = '';
        searchInput.blur();
        saveUiState();
        applyFilter();
      } else if (currentZone !== 'all' || sortColumn !== null || onlyFreshResonance || onlyHealthyFunding) {
        resetFiltersToDefault();
      } else if (selectedSymbol) {
        selectedSymbol = null;
        syncRowSelection(null);
      }
    } else if (e.key === '/' && !isEditableActive && !hasModifier) {
      e.preventDefault();
      if (tableDetailsEl && !tableDetailsEl.open) tableDetailsEl.open = true;
      if (searchInput) searchInput.focus();
    } else if (!isEditableActive && !hasModifier) {
      const isInteractiveFocused = Boolean(
        activeEl && typeof activeEl.closest === 'function' && activeEl.closest('button, a, [role="button"], [tabindex]')
      );
      if (e.key === '1') switchZone('all');
      else if (e.key === '2') switchZone('trend_long');
      else if (e.key === '3') switchZone('trend_short');
      else if (e.key === '4') switchZone('pullback');
      else if (e.key === '5') switchZone('range');
      else if (e.key === 'ArrowDown' || e.key === 'j' || e.key === 'ArrowUp' || e.key === 'k') {
        if (tvDrawer && !tvDrawer.classList.contains('hidden')) return;
        const visible = getVisibleCandidates();
        if (!visible.length) return;
        e.preventDefault();
        const delta = (e.key === 'ArrowDown' || e.key === 'j') ? 1 : -1;
        const curIdx = selectedSymbol ? visible.findIndex((c) => c.symbol === selectedSymbol) : -1;
        const nextIdx = curIdx === -1
          ? (delta > 0 ? 0 : visible.length - 1)
          : (curIdx + delta + visible.length) % visible.length;
        selectedSymbol = visible[nextIdx].symbol;
        syncRowSelection(selectedSymbol, { scroll: true });
      } else if (e.key === 'Enter' && selectedSymbol && !isInteractiveFocused) {
        e.preventDefault();
        const refs = rowRefsBySym.get(selectedSymbol);
        openCandidateChartModal(selectedSymbol, getTvSymbol(selectedSymbol), refs && refs.rowEl ? refs.rowEl.querySelector('.btn-preview-kline') : null);
      } else if ((e.key === 'c' || e.key === 'C') && selectedSymbol) {
        const tvSym = getTvSymbol(selectedSymbol);
        copyText(tvSym, `已复制: ${tvSym}`);
      }
    }
  });

  function startCountdown() {
    if (countdownTimer !== null) return;
    updateSettleCountdown();
    countdownTimer = setInterval(updateSettleCountdown, 1000);
  }

  function stopCountdown() {
    if (countdownTimer !== null) {
      clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function pauseBackgroundWork() {
    stopPolling();
    stopCountdown();
    debouncedApplyFilter.cancel();
    if (resizeRafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(resizeRafId);
      resizeRafId = null;
    }
    activeFetchId += 1;
    if (pollController) { pollController.abort(); pollController = null; }
    if (snapshotController) { snapshotController.abort(); snapshotController = null; }
    if (versionController) { versionController.abort(); versionController = null; }
    if (accountPositionsController) { accountPositionsController.abort(); accountPositionsController = null; }
    setButtonBusy(syncBtn, false);
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      pauseBackgroundWork();
    } else {
      startCountdown();
      pollingActive = true;
      const now = Date.now();
      if (now - lastSyncActivityAt >= VISIBILITY_COOLDOWN_MS) {
        lastSyncActivityAt = now;
        checkSnapshotVersion().then((reloaded) => {
          if (!reloaded && !document.hidden) syncBinancePool();
        });
        versionScheduler.schedule();
      } else {
        pollScheduler.schedule();
        versionScheduler.schedule();
      }
    }
  });

  if (typeof window.addEventListener === 'function') {
    window.addEventListener('pagehide', pauseBackgroundWork);
    window.addEventListener('pageshow', (event) => {
      if (event && event.persisted && !document.hidden) {
        startCountdown();
        startPolling();
      }
    });
  }

  if (syncBtn) syncBtn.addEventListener('click', () => syncBinancePool({ manual: true }));
  window.addEventListener('resize', scheduleTableScrollResize);

  restoreUiState();
  syncFilterToggleButtons();
  kpiCards.forEach((card) => {
    const isSelected = card.getAttribute('data-zone') === currentZone;
    card.classList.toggle('active', isSelected);
    card.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
  });
  if (searchInput && searchQuery) searchInput.value = searchQuery;
  syncSortAria();
  updateTableScrollMaxHeight();
  if (KlineModal) {
    KlineModal.init({
      visibleBars: modalVisibleBars,
      onVisibleBarsChange: (bars) => {
        modalVisibleBars = bars;
        saveUiState();
      },
      onNavigateSymbol: navigateModalSymbol,
    });
  }

  if (!document.hidden) {
    startCountdown();
    startPolling();
  } else {
    updateSettleCountdown();
  }
  if (tableDetailsEl) {
    tableDetailsEl.addEventListener('toggle', () => {
      if (tableDetailsEl.open) scheduleTableScrollResize();
    });
  }
  loadCandidateSnapshot({ force: true });
  syncActivePositionsForCockpit();
})();
