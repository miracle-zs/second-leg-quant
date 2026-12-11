(function () {
  const Common = window.SecondLegCommon;
  const Render = window.SecondLegCandidatesRender;
  const KlineModal = window.SecondLegKlineModal;
  const SignalCharts = window.SecondLegSignalCharts;
  const {
    escapeHtml,
    isFiniteNum,
    getTvSymbol,
    ensureConfig,
    fetchJsonWithTimeout,
    formatBeijingTime,
    setIfChanged,
    focusSafely,
    setButtonBusy,
    createPollScheduler,
    showToast,
    fetchPositionWatchMap,
    togglePosition1mWatch,
  } = Common;

  const {
    isValidFundingIntervalHours,
    classifyCandidate,
    renderCockpitCards,
    renderWatchlistPositionSummary,
    syncCockpitCardPrice,
    applyLiveTickerToCandidate,
  } = Render;

  const UI_STATE_KEY = 'slq_cockpit_ui_state_v4';
  const VALID_BAR_COUNTS = KlineModal ? KlineModal.VALID_BAR_COUNTS : new Set([60, 120, 168]);
  const POLL_INTERVAL_MS = 60000;
  const VERSION_CHECK_INTERVAL_MS = 30000;
  const VISIBILITY_COOLDOWN_MS = 5000;

  let candidatesState = [];
  let activePositionsList = null;
  let lastPositionsEtag = null;
  let lastPositionsSig = null;
  const activePositionsBySym = new Map();
  let positionWatchMap = null;
  let lastWatchSig = null;
  let watchController = null;

  let lastDrawingsEtag = null;
  let lastDrawingsSig = null;
  const drawingsBySym = new Map();

  let lastResonanceEtag = null;
  let lastResonanceSig = null;
  const resonanceBySym = new Map();

  let lastSignalsEtag = null;
  let lastSignalsSig = null;
  const signalsBySym = new Map();
  let signalSideFilter = 'ALL';
  let signalHoursWindow = 48;

  const prevPriceBySym = new Map();
  let currentVersion = null;
  let lastEtag = null;
  let modalVisibleBars = 120;
  let modalNavMode = 'candidate';
  let modalPosIdx = -1;

  let pollController = null;
  let snapshotController = null;
  let versionController = null;
  let accountPositionsController = null;
  let drawingsController = null;
  let resonanceController = null;
  let signalsController = null;
  let versionCheckInFlight = null;
  let countdownTimer = null;
  let pollingActive = false;
  let activeFetchId = 0;
  let activeSnapshotFetchId = 0;
  let lastSyncActivityAt = 0;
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
      sessionStorage.setItem(UI_STATE_KEY, JSON.stringify({ modalVisibleBars }));
    } catch (err) {
      console.warn('Failed to save UI state:', err);
    }
  }

  function restoreUiState() {
    try {
      const raw = sessionStorage.getItem(UI_STATE_KEY);
      if (!raw) return;
      const saved = JSON.parse(raw);
      if (saved && typeof saved === 'object' && VALID_BAR_COUNTS.has(Number(saved.modalVisibleBars))) {
        modalVisibleBars = Number(saved.modalVisibleBars);
      }
    } catch (_ignore) {
      /* noop */
    }
  }

  const syncBtn = document.getElementById('btn-manual-sync');
  const syncStatusDot = document.getElementById('sync-status-dot');
  const syncStatusBadge = document.getElementById('sync-status-badge');
  const settleCountdownEl = document.getElementById('settle-countdown');
  const poolUpdatedEl = document.getElementById('pool-updated-time');
  const cockpitGrid = document.getElementById('watchlist-cockpit-grid');
  const positionsSummaryEl = document.getElementById('watchlist-positions-summary');
  const signalSeriesGrid = document.getElementById('signal-series-grid');
  const signalSideBtns = document.querySelectorAll('.signal-side-btn');
  const signalHoursBtns = document.querySelectorAll('.signal-hours-btn');

  function updateSyncIndicator(level, note) {
    if (syncStatusDot) {
      const nextCls = level === 'warn'
        ? 'w-1.5 h-1.5 rounded-full bg-[#f0b429]'
        : 'w-1.5 h-1.5 rounded-full bg-[#22c58b]';
      setIfChanged(syncStatusDot, 'className', nextCls);
    }
    if (syncStatusBadge && note) {
      setIfChanged(syncStatusBadge, 'title', note);
    }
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

  function renderCockpit() {
    renderCockpitCards(
      cockpitGrid,
      candidatesState,
      activePositionsBySym,
      drawingsBySym,
      Date.now(),
      resonanceBySym,
      positionWatchMap
    );
    renderSignalSeries();
  }

  function renderSignalSeries() {
    if (!SignalCharts || !signalSeriesGrid) return;
    const symbols = candidatesState.length > 0
      ? candidatesState.map((c) => c.symbol)
      : Array.from(signalsBySym.keys());
    const pricesBySym = new Map();
    candidatesState.forEach((c) => {
      if (c && typeof c.symbol === 'string' && isFiniteNum(c.price) && Number(c.price) > 0) {
        pricesBySym.set(c.symbol, Number(c.price));
      }
    });
    SignalCharts.renderSignalSeriesGrid(signalSeriesGrid, symbols, signalsBySym, {
      sideFilter: signalSideFilter,
      hours: signalHoursWindow,
      pricesBySym,
      nowMs: Date.now(),
      onSelectSignal: (sym, pt) => {
        const interval = pt && pt.signal_type === 'BREAKOUT_15M' ? '15m' : '5m';
        openCandidateChartModal(sym, getTvSymbol(sym), null, interval);
      },
    });
  }

  async function syncActivePositionsForCockpit() {
    if (accountPositionsController) accountPositionsController.abort();
    const controller = new AbortController();
    accountPositionsController = controller;
    try {
      const headers = {};
      if (lastPositionsEtag) headers['If-None-Match'] = lastPositionsEtag;
      const { notModified, etag, data } = await fetchJsonWithTimeout(
        'api/account',
        { cache: 'no-store', headers, signal: controller.signal },
        8000
      );
      if (controller.signal.aborted || notModified) return false;
      if (etag) lastPositionsEtag = etag;
      const list = data && Array.isArray(data.active_positions) ? data.active_positions : [];
      const nextSig = JSON.stringify(list);
      if (nextSig === lastPositionsSig) return false;
      lastPositionsSig = nextSig;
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
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      console.warn('Cockpit active positions sync skipped:', err);
      if (activePositionsList === null) {
        renderWatchlistPositionSummary(positionsSummaryEl, null);
      }
      return false;
    } finally {
      if (accountPositionsController === controller) {
        accountPositionsController = null;
      }
    }
  }

  async function syncDrawingsForCockpit() {
    if (drawingsController) drawingsController.abort();
    const controller = new AbortController();
    drawingsController = controller;
    try {
      const headers = {};
      if (lastDrawingsEtag) headers['If-None-Match'] = lastDrawingsEtag;
      const { notModified, etag, data } = await fetchJsonWithTimeout(
        'api/drawings',
        { cache: 'no-store', headers, signal: controller.signal },
        8000
      );
      if (controller.signal.aborted || notModified) return false;
      if (etag) lastDrawingsEtag = etag;
      const mapObj = data && data.drawings && typeof data.drawings === 'object' ? data.drawings : {};
      const nextSig = JSON.stringify(mapObj);
      if (nextSig === lastDrawingsSig) return false;
      lastDrawingsSig = nextSig;
      drawingsBySym.clear();
      Object.keys(mapObj).forEach((sym) => {
        drawingsBySym.set(sym, mapObj[sym]);
      });
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      console.warn('Cockpit TV drawings sync skipped:', err);
      return false;
    } finally {
      if (drawingsController === controller) {
        drawingsController = null;
      }
    }
  }

  async function syncResonanceForCockpit() {
    if (resonanceController) resonanceController.abort();
    const controller = new AbortController();
    resonanceController = controller;
    try {
      const headers = {};
      if (lastResonanceEtag) headers['If-None-Match'] = lastResonanceEtag;
      const { notModified, etag, data } = await fetchJsonWithTimeout(
        'api/resonance',
        { cache: 'no-store', headers, signal: controller.signal },
        8000
      );
      if (controller.signal.aborted || notModified) return false;
      if (etag) lastResonanceEtag = etag;
      const mapObj = data && data.symbols && typeof data.symbols === 'object' ? data.symbols : {};
      const nextSig = JSON.stringify(mapObj);
      if (nextSig === lastResonanceSig) return false;
      lastResonanceSig = nextSig;
      resonanceBySym.clear();
      Object.keys(mapObj).forEach((sym) => {
        resonanceBySym.set(sym, mapObj[sym]);
      });
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      console.warn('Cockpit 5-TF resonance sync skipped:', err);
      return false;
    } finally {
      if (resonanceController === controller) {
        resonanceController = null;
      }
    }
  }

  async function syncSignalsForCockpit({ force = false } = {}) {
    if (signalsController) signalsController.abort();
    const controller = new AbortController();
    signalsController = controller;
    try {
      const headers = {};
      if (!force && lastSignalsEtag) headers['If-None-Match'] = lastSignalsEtag;
      const { notModified, etag, data } = await fetchJsonWithTimeout(
        `api/signals?hours=${signalHoursWindow}&limit=600`,
        { cache: 'no-store', headers, signal: controller.signal },
        8000
      );
      if (controller.signal.aborted || notModified) return false;
      if (etag) lastSignalsEtag = etag;
      const list = data && Array.isArray(data.signals) ? data.signals : [];
      const nextSig = JSON.stringify(list);
      if (!force && nextSig === lastSignalsSig) return false;
      lastSignalsSig = nextSig;
      signalsBySym.clear();
      list.forEach((sig) => {
        if (!sig || typeof sig.symbol !== 'string') return;
        const sym = sig.symbol.trim();
        if (!sym) return;
        const bucket = signalsBySym.get(sym) || [];
        bucket.push(sig);
        signalsBySym.set(sym, bucket);
      });
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      console.warn('Cockpit signals sync skipped:', err);
      return false;
    } finally {
      if (signalsController === controller) {
        signalsController = null;
      }
    }
  }

  async function syncPositionWatchForCockpit() {
    if (watchController) watchController.abort();
    const controller = new AbortController();
    watchController = controller;
    try {
      const watches = await fetchPositionWatchMap(controller.signal);
      if (controller.signal.aborted) return false;
      const nextSig = JSON.stringify(watches);
      if (nextSig === lastWatchSig) return false;
      lastWatchSig = nextSig;
      positionWatchMap = watches;
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      console.warn('Cockpit position watch sync skipped:', err);
      return false;
    } finally {
      if (watchController === controller) {
        watchController = null;
      }
    }
  }

  async function syncOverlaysForCockpit() {
    const [posChanged, drawChanged, resChanged, sigChanged, watchChanged] = await Promise.all([
      syncActivePositionsForCockpit(),
      syncDrawingsForCockpit(),
      syncResonanceForCockpit(),
      syncSignalsForCockpit(),
      syncPositionWatchForCockpit(),
    ]);
    if ((posChanged || drawChanged || resChanged || watchChanged) && candidatesState.length > 0) {
      renderCockpit();
    } else if (sigChanged) {
      renderSignalSeries();
    }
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

      const candSyms = new Set(candidatesState.map((c) => c.symbol));
      const tickMap = new Map();
      tickers.forEach((t) => {
        if (t && typeof t.symbol === 'string' && candSyms.has(t.symbol)) tickMap.set(t.symbol, t);
      });
      const premMap = new Map();
      premiums.forEach((p) => {
        if (p && typeof p.symbol === 'string' && candSyms.has(p.symbol)) premMap.set(p.symbol, p);
      });

      const nowMs = Date.now();
      candidatesState.forEach((c) => {
        const oldPrice = applyLiveTickerToCandidate(c, tickMap.get(c.symbol), premMap.get(c.symbol), prevPriceBySym);
        syncCockpitCardPrice(cockpitGrid, c, {
          animatePrice: true,
          prevPrice: oldPrice,
          prefersReducedMotion,
          drawings: drawingsBySym.get(c.symbol) || null,
          nowMs,
        });
      });

      lastSyncActivityAt = nowMs;
      const syncedStr = formatBeijingTime(lastSyncActivityAt, { format: 'time' });
      updateSyncIndicator('ok', `币安 60s 自动同步 · 最新行情 ${syncedStr}`);
      renderSignalSeries();
      syncOverlaysForCockpit();
      if (manual) showToast(`已刷新行情 (${candidatesState.length} 标的)`);
    } catch (e) {
      if (e && e.name !== 'AbortError') {
        console.warn('Binance pool sync error:', e);
        updateSyncIndicator('warn', `币安行情同步异常: ${e.message || '网络错误'}`);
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
        const shortTime = formatBeijingTime(currentVersion, { format: 'time' }).slice(0, 5);
        setIfChanged(poolUpdatedEl, 'textContent', `快照 ${shortTime}`);
        setIfChanged(poolUpdatedEl, 'title', `观察池多周期扫描时间: ${fullBeijing}`);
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

      renderCockpit();
      if (pollingActive) versionScheduler.schedule();
      if (candidatesState.length > 0) {
        handedOffToSync = true;
        syncBinancePool({ manual });
      } else {
        updateSyncIndicator('ok', '币安 60s 自动同步');
        if (pollingActive) pollScheduler.schedule();
      }
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      if (fetchId !== activeSnapshotFetchId) return false;
      console.error('Failed to load watchlist snapshot:', err);
      if (candidatesState.length > 0) {
        updateSyncIndicator('warn', '快照更新异常，保留当前展示');
        showToast('快照更新失败，已保留当前数据');
      } else {
        if (poolUpdatedEl) poolUpdatedEl.textContent = '快照异常';
        if (cockpitGrid) {
          cockpitGrid.innerHTML = `<div class="col-span-full ledger-frame px-4 py-14 text-center font-sans text-xs"><div class="text-[#f8717e]">观察池读取失败 (${escapeHtml(err.message)})，请检查后台 API 服务。</div><button type="button" id="btn-retry-candidates" class="retry-candidates-btn px-3 py-1.5 bg-[#151c27] hover:bg-[#1d2736] text-[#f1f5f9] rounded-[4px] border border-[#324055] text-xs font-medium inline-flex items-center transition-colors">立即重试</button></div>`;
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

  function openCandidateChartModal(sym, tvSym, triggerEl, requestedInterval) {
    if (!KlineModal) return;
    modalNavMode = 'candidate';
    modalPosIdx = -1;
    const idx = candidatesState.findIndex((c) => c.symbol === sym);
    if (typeof KlineModal.setNavMeta === 'function') {
      KlineModal.setNavMeta(idx, candidatesState.length);
    }
    const candidate = candidatesState.find((c) => c.symbol === sym) || null;
    const drawings = drawingsBySym.get(sym) || null;
    const signals = signalsBySym.get(sym) || [];
    KlineModal.open(
      sym,
      tvSym,
      triggerEl,
      candidate ? { type: 'candidate', candidate, drawings, signals } : undefined,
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
    modalNavMode = 'position';
    modalPosIdx = idx >= 0 ? idx : 0;
    if (typeof KlineModal.setNavMeta === 'function') {
      KlineModal.setNavMeta(modalPosIdx, allPos.length);
    }
    const signals = signalsBySym.get(sym) || [];
    KlineModal.open(sym, tvSym, triggerEl, { type: 'position', position: pos, signals }, { interval: '1h' });
  }

  function navigateModalSymbol(delta) {
    if (!KlineModal || typeof KlineModal.getCurrentSymbol !== 'function') return;
    if (modalNavMode === 'position') {
      const allPos = Array.isArray(activePositionsList) ? activePositionsList : [];
      if (allPos.length <= 1) return;
      const curIdx = modalPosIdx >= 0 && modalPosIdx < allPos.length ? modalPosIdx : 0;
      const nextIdx = (curIdx + delta + allPos.length) % allPos.length;
      const nextPos = allPos[nextIdx];
      openPositionChartModal(nextPos.symbol, getTvSymbol(nextPos.symbol), nextPos.side, null);
      return;
    }
    if (candidatesState.length <= 1) return;
    const currentSym = KlineModal.getCurrentSymbol();
    const curIdx = candidatesState.findIndex((c) => c.symbol === currentSym);
    const nextIdx = curIdx === -1 ? 0 : (curIdx + delta + candidatesState.length) % candidatesState.length;
    const nextItem = candidatesState[nextIdx];
    const keepInterval = typeof KlineModal.getCurrentInterval === 'function' ? KlineModal.getCurrentInterval() : undefined;
    openCandidateChartModal(nextItem.symbol, getTvSymbol(nextItem.symbol), null, keepInterval);
  }

  if (signalSeriesGrid) {
    signalSeriesGrid.addEventListener('click', (e) => {
      const btn = e.target.closest('.btn-signal-open-kline');
      if (!btn) return;
      const sym = btn.getAttribute('data-sym');
      if (sym) openCandidateChartModal(sym, getTvSymbol(sym), btn, '15m');
    });
  }

  if (cockpitGrid) {
    cockpitGrid.addEventListener('click', (e) => {
      if (e.target.closest('#btn-retry-candidates')) {
        e.stopPropagation();
        loadCandidateSnapshot({ force: true, manual: true });
        return;
      }
      const watchBtn = e.target.closest('.btn-toggle-1m-tp-watch');
      if (watchBtn) {
        e.stopPropagation();
        const sym = watchBtn.getAttribute('data-sym');
        const side = watchBtn.getAttribute('data-side');
        if (sym && side) {
          togglePosition1mWatch(watchBtn, sym, side, (watches) => {
            positionWatchMap = watches;
            lastWatchSig = JSON.stringify(watches);
            renderCockpit();
          });
        }
        return;
      }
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
    activeFetchId += 1;
    if (pollController) { pollController.abort(); pollController = null; }
    if (snapshotController) { snapshotController.abort(); snapshotController = null; }
    if (versionController) { versionController.abort(); versionController = null; }
    if (accountPositionsController) { accountPositionsController.abort(); accountPositionsController = null; }
    if (drawingsController) { drawingsController.abort(); drawingsController = null; }
    if (resonanceController) { resonanceController.abort(); resonanceController = null; }
    if (signalsController) { signalsController.abort(); signalsController = null; }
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

  const updateToggleGroup = (btns, activeAttr, activeVal) => {
    btns.forEach((btn) => {
      const isActive = btn.getAttribute(activeAttr) === String(activeVal);
      btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
      btn.className = btn.className
        .replace(/bg-\[#192231\]|text-\[#f1f5f9\]|font-semibold|hover:bg-\[#151c27\]|text-\[#9fb0c5\]/g, '')
        .trim() + (isActive ? ' bg-[#192231] text-[#f1f5f9] font-semibold' : ' hover:bg-[#151c27] text-[#9fb0c5]');
    });
  };

  signalSideBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      const nextSide = btn.getAttribute('data-signal-side') || 'ALL';
      if (nextSide === signalSideFilter) return;
      signalSideFilter = nextSide;
      updateToggleGroup(signalSideBtns, 'data-signal-side', signalSideFilter);
      renderSignalSeries();
    });
  });

  signalHoursBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      const nextHours = Number(btn.getAttribute('data-signal-hours') || 48);
      if (!Number.isFinite(nextHours) || nextHours === signalHoursWindow) return;
      signalHoursWindow = nextHours;
      lastSignalsEtag = null;
      updateToggleGroup(signalHoursBtns, 'data-signal-hours', signalHoursWindow);
      syncSignalsForCockpit({ force: true }).then(() => renderSignalSeries());
    });
  });

  restoreUiState();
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

  loadCandidateSnapshot({ force: true });
  syncOverlaysForCockpit();
})();
