(function (global) {
  'use strict';

  const Common = global.SecondLegCommon;
  const {
    EXT_ARROW_SVG,
    KLINE_ICON_SVG = '',
    escapeHtml,
    isFiniteNum,
    formatCryptoPrice,
    formatSignedPct,
    getTvSymbol,
    getTvUrl,
    setIfChanged,
    getPositionWatchKey,
    buildPositionWatchButtonHtml,
  } = Common;

  const priceFlashTimers = new WeakMap();

  const VALID_REGIMES = new Set(['TREND_LONG', 'TREND_SHORT', 'PULLBACK_LONG', 'PULLBACK_SHORT', 'RANGE']);

  function isValidFundingIntervalHours(val) {
    if (!isFiniteNum(val)) return false;
    const num = Number(val);
    return Number.isInteger(num) && num > 0;
  }

  function formatSignedUsdCompact(val) {
    if (!isFiniteNum(val)) return '--';
    const num = Number(val);
    const absStr = Math.abs(num).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (num < 0) return '-$' + absStr;
    if (num > 0) return '+$' + absStr;
    return '$' + absStr;
  }

  function classifyCandidate(c) {
    const regime = typeof c.regime === 'string' && VALID_REGIMES.has(c.regime) ? c.regime : 'RANGE';
    c.regime = regime;
    c.is_trend_long = regime === 'TREND_LONG';
    c.is_trend_short = regime === 'TREND_SHORT';
    c.is_pullback = regime === 'PULLBACK_LONG' || regime === 'PULLBACK_SHORT';
    c.is_range = regime === 'RANGE';
    c.is_actionable = !c.is_range;
    c.is_neg_funding = isFiniteNum(c.funding_rate_4h_pct) && Number(c.funding_rate_4h_pct) < 0;
    c.is_healthy_funding = isFiniteNum(c.funding_rate_4h_pct) && Math.abs(Number(c.funding_rate_4h_pct)) <= 0.03;
  }

  function buildTfPill(label, dir, opts) {
    const {
      spreadPct = null,
      safeSym = '',
      safeTvSym = '',
      dimmed = false,
      titleNote = '',
    } = opts || {};
    const norm = String(dir || 'NEUTRAL').toUpperCase();
    let cls = 'bg-[#151c27] text-[#7f91a8] border-[#283446] hover:border-[#3b4d66]';
    let sym = '·';
    if (norm === 'BULL') {
      cls = 'bg-[#22c58b]/12 text-[#38d99f] border-[#22c58b]/30 hover:border-[#22c58b]/60';
      sym = '↑';
    } else if (norm === 'BEAR') {
      cls = 'bg-[#f25565]/12 text-[#f8717e] border-[#f25565]/30 hover:border-[#f25565]/60';
      sym = '↓';
    }
    const spreadText = isFiniteNum(spreadPct) ? ` (${formatSignedPct(spreadPct, 2)})` : '';
    const extra = titleNote ? ` · ${titleNote}` : '';
    const titleStr = `${label} ${norm}${spreadText}${extra} · 点击看${label}图`;
    const dimCls = dimmed ? ' opacity-70' : '';
    if (safeSym && safeTvSym) {
      return `<button type="button" class="btn-preview-kline tf-pill-btn inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono tabular-nums ${cls}${dimCls}" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="${escapeHtml(label)}" title="${escapeHtml(titleStr)}">${escapeHtml(label)}${sym}</button>`;
    }
    return `<span class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono tabular-nums ${cls}${dimCls}" title="${escapeHtml(titleStr)}">${escapeHtml(label)}${sym}</span>`;
  }

  function buildTimeframeMatrixHtml(c, liveRes, safeSym, safeTvSym) {
    const res = liveRes && typeof liveRes === 'object' ? liveRes : null;
    const t1m = res ? res.trend_1m : c.trend_1m;
    const t5m = res ? res.trend_5m : c.trend_5m;
    const t15m = (res && res.trend_15m) || c.trend_15m;
    const t1h = (res && res.trend_1h) || c.trend_1h;
    const t4h = (res && res.trend_4h) || c.trend_4h;
    const t1d = c.trend_1d;
    return `<div class="inline-flex items-center gap-1 flex-wrap">
      ${buildTfPill('1m', t1m, { spreadPct: res ? res.spread_1m : null, safeSym, safeTvSym })}
      ${buildTfPill('5m', t5m, { spreadPct: res ? res.spread_5m : null, safeSym, safeTvSym })}
      ${buildTfPill('15m', t15m, { spreadPct: res ? res.spread_15m : null, safeSym, safeTvSym })}
      ${buildTfPill('1h', t1h, { spreadPct: res ? res.spread_1h : null, safeSym, safeTvSym })}
      ${buildTfPill('4h', t4h, { spreadPct: res ? res.spread_4h : null, safeSym, safeTvSym })}
      <span class="w-px h-3.5 bg-[#283446] mx-0.5" aria-hidden="true"></span>
      ${buildTfPill('1d', t1d, { safeSym, safeTvSym, dimmed: true, titleNote: '大周期参考，不参与共振告警' })}
    </div>`;
  }

  function projectLogTrendlinePrice(line, nowMs) {
    if (!line || typeof line !== 'object') return null;
    const p1 = Number(line.p1);
    const p2 = Number(line.p2);
    const rawT1 = Number(line.t1);
    const rawT2 = Number(line.t2);
    if (!Number.isFinite(p1) || !Number.isFinite(p2) || !Number.isFinite(rawT1) || !Number.isFinite(rawT2)) {
      return null;
    }
    if (p1 <= 0 || p2 <= 0 || rawT1 === rawT2) return null;
    const t1 = rawT1 < 1e11 ? rawT1 * 1000 : rawT1;
    const t2 = rawT2 < 1e11 ? rawT2 * 1000 : rawT2;
    const ts = Number.isFinite(nowMs) ? nowMs : Date.now();
    const lnP1 = Math.log(p1);
    const lnP2 = Math.log(p2);
    const proj = Math.exp(lnP1 + ((ts - t1) / (t2 - t1)) * (lnP2 - lnP1));
    return Number.isFinite(proj) && proj > 0 ? proj : null;
  }

  function resolveDrawingSlope(line) {
    if (!line || typeof line !== 'object') return 'FLAT';
    if (line.slope) return String(line.slope).toUpperCase();
    const p1 = Number(line.p1);
    const p2 = Number(line.p2);
    if (p2 < p1) return 'DESC';
    if (p2 > p1) return 'ASC';
    return 'FLAT';
  }

  function formatDrawingDistance(line, proj, currentPrice) {
    if (proj === null || !isFiniteNum(currentPrice) || Number(currentPrice) <= 0) return null;
    const distPct = ((proj - Number(currentPrice)) / Number(currentPrice)) * 100;
    const absText = Math.abs(distPct).toFixed(1) + '%';
    const slope = resolveDrawingSlope(line);
    if (slope === 'DESC') {
      if (distPct > 0) {
        return {
          text: `距 +${absText}`,
          cls: distPct <= 1.5 ? 'text-[#f5c451] font-semibold' : 'text-[#9fb0c5]',
          distPct,
        };
      }
      return { text: `已穿 +${absText}`, cls: 'text-[#38d99f] font-semibold', distPct };
    }
    if (slope === 'ASC') {
      if (distPct < 0) {
        return {
          text: `距 -${absText}`,
          cls: Math.abs(distPct) <= 1.5 ? 'text-[#f5c451] font-semibold' : 'text-[#9fb0c5]',
          distPct,
        };
      }
      return { text: `已穿 -${absText}`, cls: 'text-[#f8717e] font-semibold', distPct };
    }
    return {
      text: distPct >= 0 ? `线上 +${absText}` : `线下 -${absText}`,
      cls: Math.abs(distPct) <= 1.5 ? 'text-[#f5c451] font-semibold' : 'text-[#9fb0c5]',
      distPct,
    };
  }

  function getIntervalLines(symDrawings, intervalLabel) {
    if (!symDrawings || typeof symDrawings !== 'object') return [];
    const listKey = intervalLabel === '1h' ? 'lines_1h' : 'lines_15m';
    const singleKey = intervalLabel === '1h' ? 'line_1h' : 'line_15m';
    let lines = [];
    if (Array.isArray(symDrawings[listKey]) && symDrawings[listKey].length > 0) {
      lines = symDrawings[listKey].filter((ln) => ln && typeof ln === 'object');
    } else if (symDrawings[singleKey] && typeof symDrawings[singleKey] === 'object') {
      lines = [symDrawings[singleKey]];
    }
    if (lines.length <= 1) return lines;
    const rank = { DESC: 0, ASC: 1, FLAT: 2 };
    return lines.slice().sort((a, b) => {
      const ra = rank[resolveDrawingSlope(a)] ?? 3;
      const rb = rank[resolveDrawingSlope(b)] ?? 3;
      if (ra !== rb) return ra - rb;
      return (Number(b.server_update_time) || 0) - (Number(a.server_update_time) || 0);
    });
  }

  function buildDrawingChipHtml(line, intervalLabel, currentPrice, safeSym, safeTvSym, nowMs) {
    if (!line) {
      return `<span class="cockpit-tl-empty text-[11px] font-mono text-[#7f91a8]">${escapeHtml(intervalLabel)} 未画线</span>`;
    }
    const slope = resolveDrawingSlope(line);
    const slopeText = slope === 'DESC' ? '下降线' : (slope === 'ASC' ? '上升线' : '水平线');
    const rawIv = String(line.interval || '').trim().toUpperCase();
    const displayIv = (intervalLabel === '15m' && (rawIv === '1D' || rawIv === 'D')) ? '1D' : intervalLabel;
    const dotCol = intervalLabel === '1h'
      ? 'bg-[#f0b429]'
      : (slope === 'ASC' ? 'bg-[#c084fc]' : 'bg-[#60a5fa]');
    const lineId = String(line.id || '');
    const proj = projectLogTrendlinePrice(line, nowMs);
    const dist = formatDrawingDistance(line, proj, currentPrice);
    let distHtml = '';
    let titleStr = `TV ${displayIv} ${slopeText}`;
    if (dist) {
      distHtml = `<span class="cockpit-tl-dist ${dist.cls}" data-tl-interval="${escapeHtml(intervalLabel)}" data-tl-id="${escapeHtml(lineId)}">${escapeHtml(dist.text)}</span>`;
      titleStr += ` · 当前投影 $${formatCryptoPrice(proj)} (${dist.text})，点击看图`;
    }
    return `<button type="button" class="btn-preview-kline cockpit-tl-chip inline-flex items-center gap-1.5 px-2 py-0.5 rounded-[3px] bg-[#151c27] hover:bg-[#1d2736] border border-[#283446] hover:border-[#3b4d66] text-[11px] font-mono tabular-nums text-[#f1f5f9] transition-colors cursor-pointer" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="${escapeHtml(intervalLabel)}" title="${escapeHtml(titleStr)}">
      <span class="w-1.5 h-1.5 rounded-full ${dotCol}" aria-hidden="true"></span>
      <span>${escapeHtml(displayIv)} ${escapeHtml(slopeText)}</span>
      ${distHtml}
      <span class="text-[#7f91a8]" aria-hidden="true">${KLINE_ICON_SVG}</span>
    </button>`;
  }

  function buildDrawingGroupHtml(lines, intervalLabel, currentPrice, safeSym, safeTvSym, nowMs) {
    if (!Array.isArray(lines) || lines.length === 0) {
      return buildDrawingChipHtml(null, intervalLabel, currentPrice, safeSym, safeTvSym, nowMs);
    }
    return lines.map((ln) => buildDrawingChipHtml(ln, intervalLabel, currentPrice, safeSym, safeTvSym, nowMs)).join('');
  }

  function buildCockpitPositionStripHtml(positions, safeSym, safeTvSym, watchMap) {
    if (!Array.isArray(positions) || positions.length === 0) return '';
    return positions.map((p) => {
      const rawSym = p && typeof p.symbol === 'string' ? p.symbol.trim() : safeSym;
      const side = String(p.side || '').trim().toUpperCase();
      const watchKey = typeof getPositionWatchKey === 'function' ? getPositionWatchKey(rawSym, side) : '';
      const watchEntry = watchMap && watchKey ? watchMap[watchKey] : null;
      const watchBtnHtml = typeof buildPositionWatchButtonHtml === 'function'
        ? buildPositionWatchButtonHtml(rawSym, side, watchEntry, p.ema_1m_cross_watch)
        : '';
      const dirSign = side === 'SHORT' ? -1 : 1;
      const sideBadge = side === 'SHORT'
        ? '<span class="px-1.5 py-0.5 rounded-[3px] text-[10px] font-mono font-semibold bg-[#f25565]/15 text-[#f8717e] border border-[#f25565]/35">SHORT</span>'
        : '<span class="px-1.5 py-0.5 rounded-[3px] text-[10px] font-mono font-semibold bg-[#22c58b]/15 text-[#38d99f] border border-[#22c58b]/35">LONG</span>';
      const levStr = isFiniteNum(p.leverage) ? `${Number(p.leverage)}x` : '';
      const upnl = isFiniteNum(p.unrealized_pnl) ? Number(p.unrealized_pnl) : null;
      const pnlCls = upnl === null ? 'text-[#9fb0c5]' : (upnl > 0 ? 'text-[#38d99f]' : (upnl < 0 ? 'text-[#f8717e]' : 'text-[#f1f5f9]'));
      const roeStr = isFiniteNum(p.roe_pct) ? formatSignedPct(p.roe_pct, 1) : '--';

      const entryNum = isFiniteNum(p.entry_price) && Number(p.entry_price) > 0 ? Number(p.entry_price) : null;
      const markNum = isFiniteNum(p.mark_price) && Number(p.mark_price) > 0 ? Number(p.mark_price) : null;
      const highNum = isFiniteNum(p.highest_price) && Number(p.highest_price) > 0 ? Number(p.highest_price) : null;
      const lowNum = isFiniteNum(p.lowest_price) && Number(p.lowest_price) > 0 ? Number(p.lowest_price) : null;
      const hasAtr = isFiniteNum(p.trailing_activation_pct) && Number(p.trailing_activation_pct) > 0;
      const actPct = hasAtr ? Number(p.trailing_activation_pct) : null;

      let peakGainPct = isFiniteNum(p.pnl_pct)
        ? Number(p.pnl_pct)
        : (entryNum !== null && markNum !== null ? ((markNum - entryNum) * dirSign / entryNum) * 100 : null);
      if (side === 'LONG' && entryNum !== null && highNum !== null) {
        const g = ((highNum - entryNum) / entryNum) * 100;
        peakGainPct = peakGainPct === null ? g : Math.max(peakGainPct, g);
      } else if (side === 'SHORT' && entryNum !== null && lowNum !== null) {
        const g = ((entryNum - lowNum) / entryNum) * 100;
        peakGainPct = peakGainPct === null ? g : Math.max(peakGainPct, g);
      }

      const entryStr = entryNum !== null ? `@ $${formatCryptoPrice(entryNum)}` : '';
      let atrStatusHtml;
      if (p.trailing_stop_triggered) {
        const stopStr = isFiniteNum(p.trailing_stop_price) && Number(p.trailing_stop_price) > 0
          ? `$${formatCryptoPrice(p.trailing_stop_price)}`
          : '';
        atrStatusHtml = `<span class="text-[#38d99f] font-semibold">已锁利 ${escapeHtml(stopStr)}</span>`;
      } else if (hasAtr) {
        const progressPct = peakGainPct !== null ? Math.max(0, Math.min(100, (peakGainPct / actPct) * 100)) : 0;
        const isWarm = peakGainPct !== null && peakGainPct >= actPct * 0.65;
        const label = peakGainPct !== null ? `${formatSignedPct(peakGainPct, 1)} / +${actPct.toFixed(1)}%` : `目标 +${actPct.toFixed(1)}%`;
        atrStatusHtml = `<span class="inline-flex items-center gap-1.5">峰值 <span class="${isWarm ? 'text-[#f5c451] font-semibold' : 'text-[#9fb0c5]'}">${escapeHtml(label)}</span><span class="w-10 h-1 bg-[#1c2532] rounded-[1px] overflow-hidden inline-block align-middle"><span class="block h-full ${isWarm ? 'bg-[#f0b429]' : 'bg-[#3b82f6]'}" style="width: ${progressPct.toFixed(1)}%"></span></span></span>`;
      } else {
        atrStatusHtml = '<span class="text-[#f5c451]">ATR 待同步</span>';
      }

      const tlInterval = p.trendline && p.trendline.interval ? String(p.trendline.interval).toUpperCase() : '';
      const is1hLine = tlInterval === '60' || tlInterval === '60M' || tlInterval === '1H';
      const hasTl = Boolean(p.trendline && (p.trendline.id || p.trendline.p1)) || (typeof p.trendline_label === 'string' && p.trendline_label.trim() !== '' && p.trendline_label.trim() !== '--');
      let defenseBadge;
      if (p.stop_loss_notified) {
        defenseBadge = '<span class="text-[#f8717e] font-semibold">已推止损</span>';
      } else if (!hasTl) {
        defenseBadge = '<span class="text-[#f5c451]">待画防守线</span>';
      } else if (is1hLine) {
        defenseBadge = '<span class="text-[#38d99f]">1h巡检</span>';
      } else {
        defenseBadge = '<span class="text-[#8ab8ff]">15m兜底</span>';
      }

      return `<div class="cockpit-pos-strip px-2.5 py-1.5 rounded-[4px] bg-[#0e1520] border border-[#283446] flex flex-col gap-1 text-[11px]">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 font-mono tabular-nums min-w-0 flex-wrap">
            ${sideBadge}
            ${levStr ? `<span class="text-[#9fb0c5]">${escapeHtml(levStr)}</span>` : ''}
            ${entryStr ? `<span class="text-[#7f91a8] text-[10px]">${escapeHtml(entryStr)}</span>` : ''}
            <span class="font-bold ${pnlCls}">${escapeHtml(formatSignedUsdCompact(upnl))}</span>
            <span class="text-[10px] ${pnlCls}">(${escapeHtml(roeStr)})</span>
          </div>
          <div class="flex items-center gap-1 shrink-0">
            ${watchBtnHtml}
            <button type="button" class="btn-preview-pos-kline row-kline-chip shrink-0" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-side="${escapeHtml(side)}" title="打开 ${safeSym} ${escapeHtml(side)} 1h 风控图">1h风控图</button>
          </div>
        </div>
        <div class="flex items-center justify-between gap-2 text-[10px] font-mono tabular-nums text-[#9fb0c5]">
          <div>${atrStatusHtml}</div>
          <div>${defenseBadge}</div>
        </div>
      </div>`;
    }).join('');
  }

  function renderWatchlistPositionSummary(summaryEl, activePositions) {
    if (!summaryEl) return;
    if (!Array.isArray(activePositions)) {
      summaryEl.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-[#4b5c75]" aria-hidden="true"></span><span>账户未连</span>';
      return;
    }
    if (activePositions.length === 0) {
      summaryEl.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-[#22c58b]" aria-hidden="true"></span><span>当前空仓</span>';
      return;
    }
    const parts = activePositions.slice(0, 2).map((p) => {
      const base = String(p.symbol || '').replace(/USDT$/, '');
      const side = String(p.side || '').toUpperCase();
      const sCls = side === 'SHORT' ? 'text-[#f8717e]' : 'text-[#38d99f]';
      const upnl = isFiniteNum(p.unrealized_pnl) ? Number(p.unrealized_pnl) : null;
      const pCls = upnl === null ? 'text-[#9fb0c5]' : (upnl >= 0 ? 'text-[#38d99f]' : 'text-[#f8717e]');
      return `<span class="font-mono"><span class="text-[#f1f5f9] font-semibold">${escapeHtml(base)}</span> <span class="${sCls}">${escapeHtml(side)}</span> <span class="${pCls}">${escapeHtml(formatSignedUsdCompact(upnl))}</span></span>`;
    });
    const extra = activePositions.length > 2 ? `<span class="text-[#7f91a8]">+${activePositions.length - 2}</span>` : '';
    summaryEl.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[#f0b429]" aria-hidden="true"></span><span class="text-[#f5c451] font-semibold">${activePositions.length} 持仓</span><span class="hidden md:inline-flex items-center gap-1.5">${parts.join('<span class="text-[#324055]">·</span>')}${extra}</span>`;
  }

  function triggerPriceFlash(priceEl, isUp) {
    if (!priceEl || !priceEl.classList) return;
    const flashClass = isUp ? 'price-flash-up' : 'price-flash-down';
    const prevTimer = priceFlashTimers.get(priceEl);
    if (prevTimer) {
      clearTimeout(prevTimer);
      priceFlashTimers.delete(priceEl);
    }
    priceEl.classList.remove('price-flash-up', 'price-flash-down');
    priceEl.classList.add(flashClass);
    const tid = setTimeout(() => {
      priceEl.classList.remove('price-flash-up', 'price-flash-down');
      priceFlashTimers.delete(priceEl);
    }, 520);
    if (tid && typeof tid.unref === 'function') tid.unref();
    priceFlashTimers.set(priceEl, tid);
  }

  function renderCockpitCards(container, list, positionsBySym, drawingsBySym, nowMs, resonanceBySym, watchMap) {
    if (!container) return;
    if (!list.length) {
      container.innerHTML = '<div class="col-span-full ledger-frame px-4 py-12 text-center text-xs text-[#9fb0c5]">观察池快照尚未生成，请点击右上角「刷新」重试</div>';
      return;
    }
    const tsNow = Number.isFinite(nowMs) ? nowMs : Date.now();
    const html = list.map((c) => {
      const sym = c.symbol;
      const safeSym = escapeHtml(sym);
      const tvSym = getTvSymbol(sym);
      const safeTvSym = escapeHtml(tvSym);
      const tv15Url = getTvUrl(tvSym, null, '15m');
      const tv1hUrl = getTvUrl(tvSym, null, '1h');
      const symPositions = positionsBySym && typeof positionsBySym.get === 'function' ? positionsBySym.get(sym) : null;
      const symDrawings = drawingsBySym && typeof drawingsBySym.get === 'function' ? drawingsBySym.get(sym) : null;
      const symResonance = resonanceBySym && typeof resonanceBySym.get === 'function' ? resonanceBySym.get(sym) : null;
      const resState = symResonance && typeof symResonance.state === 'string' ? symResonance.state.toUpperCase() : 'NONE';
      const cardAccent = resState === 'LONG'
        ? 'border-t-2 border-t-[#22c58b]'
        : (resState === 'SHORT' ? 'border-t-2 border-t-[#f25565]' : 'border-t-2 border-t-[#283446]');
      const resBadgeHtml = resState === 'LONG'
        ? '<span class="px-1.5 py-0.5 rounded-[3px] text-[10px] font-mono font-semibold bg-[#22c58b]/20 text-[#38d99f] border border-[#22c58b]/45" title="4h/1h/15m/5m/1m 五周期 EMA(5/10) 全多共振">5周期多共振</span>'
        : (resState === 'SHORT'
          ? '<span class="px-1.5 py-0.5 rounded-[3px] text-[10px] font-mono font-semibold bg-[#f25565]/20 text-[#f8717e] border border-[#f25565]/45" title="4h/1h/15m/5m/1m 五周期 EMA(5/10) 全空共振">5周期空共振</span>'
          : '');
      const posStripHtml = buildCockpitPositionStripHtml(symPositions, safeSym, safeTvSym, watchMap);

      const priceStr = escapeHtml(formatCryptoPrice(c.price));
      const chgCls = isFiniteNum(c.price_chg_24h)
        ? (c.price_chg_24h > 0 ? 'text-[#38d99f]' : (c.price_chg_24h < 0 ? 'text-[#f8717e]' : 'text-[#f1f5f9]'))
        : 'text-[#7f91a8]';
      const chgStr = escapeHtml(formatSignedPct(c.price_chg_24h, 2));

      const atrStr = isFiniteNum(c.atr_1h_pct) ? `${Number(c.atr_1h_pct).toFixed(2)}%` : '--';
      const beStr = isFiniteNum(c.atr_activation_pct) && isFiniteNum(c.atr_lock_pct)
        ? `+${Number(c.atr_activation_pct).toFixed(1)}%→+${Number(c.atr_lock_pct).toFixed(1)}%`
        : '--';

      const lines15m = getIntervalLines(symDrawings, '15m');
      const lines1h = getIntervalLines(symDrawings, '1h');
      const tl15Html = buildDrawingGroupHtml(lines15m, '15m', c.price, safeSym, safeTvSym, tsNow);
      const tl1hHtml = buildDrawingGroupHtml(lines1h, '1h', c.price, safeSym, safeTvSym, tsNow);

      return `<article class="cockpit-card ledger-frame ${cardAccent} p-4 flex flex-col gap-3" data-cockpit-sym="${safeSym}">
        <div class="flex items-start justify-between gap-2">
          <div class="flex items-center gap-2 min-w-0 flex-wrap">
            <button type="button" class="btn-preview-kline sym-kline-trigger text-left" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="15m" title="查看 ${safeSym} 15m 极速 K 线">
              <span><span class="text-lg font-bold font-sans text-[#f1f5f9] tracking-tight">${escapeHtml(sym.replace(/USDT$/, ''))}</span><span class="text-[11px] font-mono text-[#7f91a8]">USDT</span></span>
              <span class="kline-affordance" aria-hidden="true">${KLINE_ICON_SVG}</span>
            </button>
            ${resBadgeHtml}
          </div>
          <div class="text-right font-mono tabular-nums shrink-0">
            <div class="cockpit-price text-xl font-bold text-[#f1f5f9] leading-tight tracking-tight">$${priceStr}</div>
            <div class="cockpit-chg text-xs font-semibold mt-0.5 ${chgCls}">${chgStr}</div>
          </div>
        </div>

        ${posStripHtml}

        <div class="flex items-center justify-between gap-2 flex-wrap">
          ${buildTimeframeMatrixHtml(c, symResonance, safeSym, safeTvSym)}
          <div class="inline-flex items-center gap-1 text-[11px] font-mono tabular-nums text-right" title="建仓锁定 1h ATR(14)% 自动计算动态保本激活与锁利线">
            <span class="text-[#9fb0c5]">ATR</span>
            <span class="text-[#f1f5f9] font-semibold">${escapeHtml(atrStr)}</span>
            <span class="text-[#8ab8ff] ml-0.5">${escapeHtml(beStr)}</span>
            <button type="button" class="info-tip-btn ml-0.5" aria-label="ATR 动态保本说明" aria-expanded="false" data-tip="建仓锁定 1h ATR(14)%：浮盈达 +3.0×ATR 自动激活保本，回撤触及 +0.6×ATR 推送锁利离场。">?</button>
          </div>
        </div>

        <div class="mt-auto flex items-center justify-between gap-2 pt-2.5 border-t border-[#1c2532]">
          <div class="flex items-center gap-1.5 flex-wrap min-w-0">
            ${tl15Html}
            ${tl1hHtml}
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <a href="${escapeHtml(tv15Url)}" target="_blank" rel="noopener noreferrer" class="cockpit-btn cockpit-btn-tv" title="在 TradingView 15m 画入场线"><span>TV 15m</span>${EXT_ARROW_SVG}</a>
            <a href="${escapeHtml(tv1hUrl)}" target="_blank" rel="noopener noreferrer" class="cockpit-btn cockpit-btn-tv" title="在 TradingView 1h 画防守线"><span>TV 1h</span>${EXT_ARROW_SVG}</a>
          </div>
        </div>
      </article>`;
    }).join('');
    container.innerHTML = html;
  }

  function syncCockpitCardPrice(container, c, opts) {
    if (!container) return;
    const card = container.querySelector(`[data-cockpit-sym="${c.symbol}"]`);
    if (!card) return;
    const {
      animatePrice = false,
      prevPrice = undefined,
      prefersReducedMotion = false,
      drawings = null,
      nowMs = Date.now(),
    } = opts || {};
    const priceEl = card.querySelector('.cockpit-price');
    const chgEl = card.querySelector('.cockpit-chg');

    if (priceEl && isFiniteNum(c.price)) {
      if (animatePrice && prevPrice !== undefined && prevPrice !== c.price && !prefersReducedMotion) {
        triggerPriceFlash(priceEl, c.price > prevPrice);
      }
      setIfChanged(priceEl, 'textContent', '$' + formatCryptoPrice(c.price));
    }
    if (chgEl && isFiniteNum(c.price_chg_24h)) {
      setIfChanged(chgEl, 'textContent', formatSignedPct(c.price_chg_24h, 2));
      const chgCls = c.price_chg_24h > 0 ? 'text-[#38d99f]' : (c.price_chg_24h < 0 ? 'text-[#f8717e]' : 'text-[#f1f5f9]');
      setIfChanged(chgEl, 'className', `cockpit-chg text-xs font-semibold mt-0.5 ${chgCls}`);
    }
    if (drawings && isFiniteNum(c.price) && Number(c.price) > 0) {
      const updateGroupDist = (intervalLabel) => {
        const lines = getIntervalLines(drawings, intervalLabel);
        for (let i = 0; i < lines.length; i += 1) {
          const line = lines[i];
          const lineId = String(line.id || '');
          const distEl = lineId
            ? card.querySelector(`.cockpit-tl-dist[data-tl-interval="${intervalLabel}"][data-tl-id="${lineId}"]`)
            : card.querySelector(`.cockpit-tl-dist[data-tl-interval="${intervalLabel}"]`);
          if (!distEl) continue;
          const proj = projectLogTrendlinePrice(line, nowMs);
          const dist = formatDrawingDistance(line, proj, c.price);
          if (!dist) continue;
          setIfChanged(distEl, 'textContent', dist.text);
          setIfChanged(distEl, 'className', `cockpit-tl-dist ${dist.cls}`);
        }
      };
      updateGroupDist('15m');
      updateGroupDist('1h');
    }
  }

  function applyLiveTickerToCandidate(c, t, pr, prevPriceBySym) {
    const sym = c.symbol;
    let oldPrice;
    if (t) {
      const pVal = parseFloat(t.lastPrice);
      const chgVal = parseFloat(t.priceChangePercent);
      const highVal = parseFloat(t.highPrice);
      const lowVal = parseFloat(t.lowPrice);
      const volVal = parseFloat(t.quoteVolume);
      if (isFiniteNum(pVal) && pVal > 0) {
        oldPrice = prevPriceBySym.get(sym);
        prevPriceBySym.set(sym, pVal);
        c.price = pVal;
        if (isFiniteNum(c.open_interest) && c.open_interest >= 0) {
          c.open_interest_usd = c.open_interest * pVal;
        }
      }
      if (isFiniteNum(highVal) && highVal > 0) c.high_24h = highVal;
      if (isFiniteNum(lowVal) && lowVal > 0) c.low_24h = lowVal;
      if (isFiniteNum(chgVal)) c.price_chg_24h = chgVal;
      if (isFiniteNum(volVal) && volVal >= 0) c.volume_24h_usd = volVal;
    }
    if (pr) {
      const settleVal = parseFloat(pr.lastFundingRate) * 100;
      const interval = c.funding_interval_hours;
      if (isFiniteNum(settleVal)) {
        c.funding_rate_pct = settleVal;
        c.funding_rate_4h_pct = isValidFundingIntervalHours(interval) ? settleVal * (4.0 / Number(interval)) : null;
      }
    }
    classifyCandidate(c);
    return oldPrice;
  }

  global.SecondLegCandidatesRender = Object.freeze({
    isValidFundingIntervalHours,
    classifyCandidate,
    projectLogTrendlinePrice,
    renderCockpitCards,
    renderWatchlistPositionSummary,
    syncCockpitCardPrice,
    applyLiveTickerToCandidate,
  });
})(window);
