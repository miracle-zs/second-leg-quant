(function (global) {
  'use strict';

  const Common = global.SecondLegCommon;
  const {
    EXT_ARROW_SVG,
    escapeHtml,
    isFiniteNum,
    formatCryptoPrice,
    formatSignedPct,
    getTvSymbol,
    getTvUrl,
    setIfChanged,
  } = Common;

  const DEFAULT_HIGH_TURNOVER_THRESHOLD = 1.5;
  const MAX_CONCURRENT_PRICE_FLASH = 24;
  const priceFlashTimers = new WeakMap();
  const selectedSymByMap = new WeakMap();

  const REGIME_SPECS = {
    TREND_LONG: {
      badgeText: '流畅多头',
      badgeClass: 'sym-res-badge shrink-0 inline-block px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#22c58b]/15 text-[#38d99f] border border-[#22c58b]/35',
      cardAccent: 'border-t-2 border-t-[#22c58b]',
      rowClass: 'regime-long-row candidate-row',
      actionHint: '15m 下降线突破做多 · 1h 上升线防守',
    },
    TREND_SHORT: {
      badgeText: '流畅空头',
      badgeClass: 'sym-res-badge shrink-0 inline-block px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#f25565]/15 text-[#f8717e] border border-[#f25565]/35',
      cardAccent: 'border-t-2 border-t-[#f25565]',
      rowClass: 'regime-short-row candidate-row',
      actionHint: '15m 上升线跌破做空 · 1h 下降线防守',
    },
    PULLBACK_LONG: {
      badgeText: '多头回踩',
      badgeClass: 'sym-res-badge shrink-0 inline-block px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#f0b429]/15 text-[#f5c451] border border-[#f0b429]/35',
      cardAccent: 'border-t-2 border-t-[#f0b429]',
      rowClass: 'regime-pullback-row candidate-row',
      actionHint: '4h多头 / 1h回踩 · 画 15m 下降线等突破',
    },
    PULLBACK_SHORT: {
      badgeText: '空头反抽',
      badgeClass: 'sym-res-badge shrink-0 inline-block px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#f0b429]/15 text-[#f5c451] border border-[#f0b429]/35',
      cardAccent: 'border-t-2 border-t-[#f0b429]',
      rowClass: 'regime-pullback-row candidate-row',
      actionHint: '4h空头 / 1h反抽 · 画 15m 上升线等跌破',
    },
    RANGE: {
      badgeText: '震荡观望',
      badgeClass: 'sym-res-badge shrink-0 inline-block px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-medium bg-[#151c27] text-[#9fb0c5] border border-[#283446]',
      cardAccent: 'border-t-2 border-t-[#324055]',
      rowClass: 'candidate-row',
      actionHint: '趋势效率偏低 · 保持观望不硬做',
    },
  };

  function isValidFundingIntervalHours(val) {
    if (!isFiniteNum(val)) return false;
    const num = Number(val);
    return Number.isInteger(num) && num > 0;
  }

  function formatBillionsOrMillions(val) {
    if (!isFiniteNum(val)) return '--';
    const num = Number(val);
    if (Math.abs(num) >= 1e9) return '$' + (num / 1e9).toFixed(2) + 'B';
    return '$' + (num / 1e6).toFixed(1) + 'M';
  }

  function classifyCandidate(c) {
    const regime = typeof c.regime === 'string' && REGIME_SPECS[c.regime] ? c.regime : 'RANGE';
    c.regime = regime;
    c.is_trend_long = regime === 'TREND_LONG';
    c.is_trend_short = regime === 'TREND_SHORT';
    c.is_pullback = regime === 'PULLBACK_LONG' || regime === 'PULLBACK_SHORT';
    c.is_range = regime === 'RANGE';
    c.is_actionable = !c.is_range;
    c.is_neg_funding = isFiniteNum(c.funding_rate_4h_pct) && Number(c.funding_rate_4h_pct) < 0;
    c.is_healthy_funding = isFiniteNum(c.funding_rate_4h_pct) && Math.abs(Number(c.funding_rate_4h_pct)) <= 0.03;
  }

  function getRegimeSpec(regime) {
    return REGIME_SPECS[regime] || REGIME_SPECS.RANGE;
  }

  function getFundingClass(fr4h) {
    if (!isFiniteNum(fr4h)) return 'sym-fr-4h font-mono tabular-nums text-[#7f91a8]';
    const val = Number(fr4h);
    if (val <= -0.025) return 'sym-fr-4h font-mono tabular-nums text-[#f8717e] font-bold';
    if (val >= 0.03) return 'sym-fr-4h font-mono tabular-nums text-[#f5c451] font-semibold';
    if (val < 0) return 'sym-fr-4h font-mono tabular-nums text-[#f8717e]';
    return 'sym-fr-4h font-mono tabular-nums text-[#9fb0c5]';
  }

  function getPosBarColor(posPct) {
    if (!isFiniteNum(posPct)) return 'bg-[#3b82f6]';
    if (posPct <= 25) return 'bg-[#22c58b]';
    if (posPct >= 75) return 'bg-[#f0b429]';
    return 'bg-[#3b82f6]';
  }

  function formatTickerDisplayHtml(sym) {
    if (sym.endsWith('USDT') && sym.length > 4) {
      const base = escapeHtml(sym.slice(0, -4));
      return `<span class="text-[#f1f5f9] font-bold font-sans text-[13px] tracking-tight">${base}</span><span class="text-[#7f91a8] font-mono text-[10px]">USDT</span>`;
    }
    return `<span class="text-[#f1f5f9] font-bold font-sans text-[13px] tracking-tight">${escapeHtml(sym)}</span>`;
  }

  function buildIntervalBadge(interval) {
    if (isFiniteNum(interval) && Number(interval) > 0) {
      const cls = Number(interval) === 1 ? 'text-[#f5c451] font-semibold' : 'text-[#7f91a8]';
      return `<span class="text-[10px] font-mono ${cls}">${escapeHtml(interval)}h</span>`;
    }
    return '<span class="text-[10px] font-mono text-[#7f91a8]">--</span>';
  }

  function buildTfPill(label, dir) {
    const norm = String(dir || 'NEUTRAL').toUpperCase();
    let cls = 'bg-[#151c27] text-[#7f91a8] border-[#283446]';
    let sym = '·';
    if (norm === 'BULL') {
      cls = 'bg-[#22c58b]/12 text-[#38d99f] border-[#22c58b]/30';
      sym = '↑';
    } else if (norm === 'BEAR') {
      cls = 'bg-[#f25565]/12 text-[#f8717e] border-[#f25565]/30';
      sym = '↓';
    }
    return `<span class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono tabular-nums ${cls}" title="${escapeHtml(label)} ${escapeHtml(norm)}">${escapeHtml(label)}${sym}</span>`;
  }

  function buildTimeframeMatrixHtml(c) {
    return `<div class="inline-flex items-center justify-end gap-1 whitespace-nowrap">
      ${buildTfPill('15m', c.trend_15m)}
      ${buildTfPill('1h', c.trend_1h)}
      ${buildTfPill('4h', c.trend_4h)}
      ${buildTfPill('1d', c.trend_1d)}
    </div>`;
  }

  function buildAtrCellHtml(c) {
    if (!isFiniteNum(c.atr_1h_pct)) {
      return '<span class="text-[#7f91a8] font-mono text-xs">--</span>';
    }
    const atrPct = Number(c.atr_1h_pct).toFixed(2) + '%';
    const actText = isFiniteNum(c.atr_activation_pct) && isFiniteNum(c.atr_lock_pct)
      ? `+${Number(c.atr_activation_pct).toFixed(2)}% → +${Number(c.atr_lock_pct).toFixed(2)}%`
      : '--';
    return `<div class="inline-flex flex-col items-end font-mono tabular-nums">
      <span class="text-[#f1f5f9] font-semibold">${escapeHtml(atrPct)}</span>
      <span class="text-[10px] text-[#8ab8ff] mt-0.5">${escapeHtml(actText)}</span>
    </div>`;
  }

  function buildSmoothnessHtml(c) {
    const score = isFiniteNum(c.smoothness_score) ? Number(c.smoothness_score) : null;
    const adxStr = isFiniteNum(c.adx_1h) ? Number(c.adx_1h).toFixed(1) : '--';
    const erStr = isFiniteNum(c.er_1h) ? Number(c.er_1h).toFixed(2) : '--';
    const scoreCls = score === null
      ? 'text-[#7f91a8]'
      : (score >= 60 ? 'text-[#38d99f] font-semibold' : (score >= 40 ? 'text-[#f5c451] font-medium' : 'text-[#9fb0c5]'));
    return `<div class="inline-flex flex-col items-end font-mono tabular-nums">
      <span class="${scoreCls}">${score !== null ? score + ' 分' : '--'}</span>
      <span class="text-[10px] text-[#7f91a8] mt-0.5">ADX ${escapeHtml(adxStr)} · ER ${escapeHtml(erStr)}</span>
    </div>`;
  }

  function buildDurationHtml(c) {
    const entryStr = c.regime_entry_time
      ? `<div class="text-[10px] font-mono tabular-nums text-[#7f91a8] mt-0.5">${escapeHtml(c.regime_entry_time)}</div>`
      : '';
    if (!isFiniteNum(c.regime_duration_hours) || Number(c.regime_duration_hours) < 0) {
      return `<div><span class="text-[#7f91a8] font-mono text-xs">--</span>${entryStr}</div>`;
    }
    const hrs = Math.floor(Number(c.regime_duration_hours));
    let label;
    if (hrs === 0) {
      label = '<span class="text-[11px] font-sans font-semibold text-[#38d99f]">刚切换</span>';
    } else if (hrs < 24) {
      label = `<span class="text-[11px] font-mono tabular-nums text-[#f1f5f9]">${hrs}h</span>`;
    } else {
      const days = Math.floor(hrs / 24);
      const rem = hrs % 24;
      label = `<span class="text-[11px] font-mono tabular-nums text-[#9fb0c5]">${days}d ${rem}h</span>`;
    }
    return `<div>${label}${entryStr}</div>`;
  }

  function computePositionPct(p, low, high) {
    if (!isFiniteNum(p) || !isFiniteNum(low) || !isFiniteNum(high) || high <= low) return null;
    return Math.max(0, Math.min(100, ((p - low) / (high - low)) * 100));
  }

  function getSortMetric(c, col) {
    switch (col) {
      case 'price':
        return isFiniteNum(c.price) ? c.price : NaN;
      case 'chg':
        return isFiniteNum(c.price_chg_24h) ? c.price_chg_24h : NaN;
      case 'atr':
        return isFiniteNum(c.atr_1h_pct) ? c.atr_1h_pct : NaN;
      case 'smooth':
        return isFiniteNum(c.smoothness_score) ? c.smoothness_score : NaN;
      case 'vol':
        return isFiniteNum(c.volume_24h_usd) ? c.volume_24h_usd : NaN;
      case 'fr':
        return isFiniteNum(c.funding_rate_4h_pct) ? c.funding_rate_4h_pct : NaN;
      case 'duration':
        return isFiniteNum(c.regime_duration_hours) ? c.regime_duration_hours : NaN;
      default:
        return NaN;
    }
  }

  function updateKpiCards(kpiEls, list) {
    const total = list.length;
    let longCount = 0;
    let shortCount = 0;
    let pullbackCount = 0;
    let rangeCount = 0;
    let atrSum = 0;
    let atrCnt = 0;
    const allSyms = [];
    const longSyms = [];
    const shortSyms = [];
    const pullbackSyms = [];
    const rangeSyms = [];

    for (let i = 0; i < total; i += 1) {
      const c = list[i];
      const base = c.symbol.replace(/USDT$/, '');
      if (allSyms.length < 5) allSyms.push(base);
      if (isFiniteNum(c.atr_1h_pct)) {
        atrSum += Number(c.atr_1h_pct);
        atrCnt += 1;
      }
      if (c.is_trend_long) {
        longCount += 1;
        if (longSyms.length < 3) longSyms.push(base);
      } else if (c.is_trend_short) {
        shortCount += 1;
        if (shortSyms.length < 3) shortSyms.push(base);
      } else if (c.is_pullback) {
        pullbackCount += 1;
        if (pullbackSyms.length < 3) pullbackSyms.push(base);
      } else {
        rangeCount += 1;
        if (rangeSyms.length < 3) rangeSyms.push(base);
      }
    }

    const avgAtr = atrCnt > 0 ? `${(atrSum / atrCnt).toFixed(2)}%` : '--';
    const pctLabel = (cnt) => (total > 0 ? `${((cnt / total) * 100).toFixed(0)}%` : '--');
    const pctWidth = (cnt) => (total > 0 ? `${Math.min(100, (cnt / total) * 100).toFixed(1)}%` : '0%');

    setIfChanged(kpiEls.allCount, 'textContent', String(total));
    setIfChanged(kpiEls.allSub, 'textContent', `均 1h ATR ${avgAtr}`);
    setIfChanged(kpiEls.allSample, 'textContent', allSyms.join(' · ') || '--');
    if (kpiEls.allBar && kpiEls.allBar.style) setIfChanged(kpiEls.allBar.style, 'width', total > 0 ? '100%' : '0%');

    setIfChanged(kpiEls.longCount, 'textContent', String(longCount));
    setIfChanged(kpiEls.longPct, 'textContent', pctLabel(longCount));
    setIfChanged(kpiEls.longSample, 'textContent', longSyms.join(' · ') || '暂无');
    if (kpiEls.longBar && kpiEls.longBar.style) setIfChanged(kpiEls.longBar.style, 'width', pctWidth(longCount));

    setIfChanged(kpiEls.shortCount, 'textContent', String(shortCount));
    setIfChanged(kpiEls.shortPct, 'textContent', pctLabel(shortCount));
    setIfChanged(kpiEls.shortSample, 'textContent', shortSyms.join(' · ') || '暂无');
    if (kpiEls.shortBar && kpiEls.shortBar.style) setIfChanged(kpiEls.shortBar.style, 'width', pctWidth(shortCount));

    setIfChanged(kpiEls.pullbackCount, 'textContent', String(pullbackCount));
    setIfChanged(kpiEls.pullbackPct, 'textContent', pctLabel(pullbackCount));
    setIfChanged(kpiEls.pullbackSample, 'textContent', pullbackSyms.join(' · ') || '暂无');
    if (kpiEls.pullbackBar && kpiEls.pullbackBar.style) setIfChanged(kpiEls.pullbackBar.style, 'width', pctWidth(pullbackCount));

    setIfChanged(kpiEls.rangeCount, 'textContent', String(rangeCount));
    setIfChanged(kpiEls.rangePct, 'textContent', pctLabel(rangeCount));
    setIfChanged(kpiEls.rangeSample, 'textContent', rangeSyms.join(' · ') || '暂无');
    if (kpiEls.rangeBar && kpiEls.rangeBar.style) setIfChanged(kpiEls.rangeBar.style, 'width', pctWidth(rangeCount));
  }

  function formatSignedUsdCompact(val) {
    if (!isFiniteNum(val)) return '--';
    const num = Number(val);
    const absStr = Math.abs(num).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (num < 0) return '-$' + absStr;
    if (num > 0) return '+$' + absStr;
    return '$' + absStr;
  }

  function buildCockpitPositionStripHtml(positions, safeSym, safeTvSym) {
    if (!Array.isArray(positions) || positions.length === 0) return '';
    return positions.map((p) => {
      const side = String(p.side || '').trim().toUpperCase();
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
        atrStatusHtml = `<span class="inline-flex items-center gap-1.5"><span class="${isWarm ? 'text-[#f5c451] font-semibold' : 'text-[#9fb0c5]'}">${escapeHtml(label)}</span><span class="w-10 h-1 bg-[#1c2532] rounded-[1px] overflow-hidden inline-block align-middle"><span class="block h-full ${isWarm ? 'bg-[#f0b429]' : 'bg-[#3b82f6]'}" style="width: ${progressPct.toFixed(1)}%"></span></span></span>`;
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

      return `<div class="cockpit-pos-strip px-2.5 py-2 rounded-[4px] bg-[#0e1520] border border-[#283446] flex flex-col gap-1.5 text-[11px]">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 font-mono tabular-nums">
            ${sideBadge}
            ${levStr ? `<span class="text-[#9fb0c5]">${escapeHtml(levStr)}</span>` : ''}
            <span class="font-bold ${pnlCls}">${escapeHtml(formatSignedUsdCompact(upnl))}</span>
            <span class="text-[10px] ${pnlCls}">(${escapeHtml(roeStr)})</span>
          </div>
          <button type="button" class="btn-preview-pos-kline row-kline-chip" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-side="${escapeHtml(side)}" title="打开 ${safeSym} ${escapeHtml(side)} 1h 风控图">1h风控图</button>
        </div>
        <div class="flex items-center justify-between gap-2 text-[10px] font-mono tabular-nums text-[#9fb0c5]">
          <div>保本 ${atrStatusHtml}</div>
          <div>${defenseBadge}</div>
        </div>
      </div>`;
    }).join('');
  }

  function renderWatchlistPositionSummary(summaryEl, activePositions) {
    if (!summaryEl) return;
    if (!Array.isArray(activePositions)) {
      summaryEl.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-[#4b5c75]" aria-hidden="true"></span><span>账户未连接</span>';
      return;
    }
    if (activePositions.length === 0) {
      summaryEl.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-[#22c58b]" aria-hidden="true"></span><span>当前空仓</span>';
      return;
    }
    const parts = activePositions.slice(0, 3).map((p) => {
      const base = String(p.symbol || '').replace(/USDT$/, '');
      const side = String(p.side || '').toUpperCase();
      const sCls = side === 'SHORT' ? 'text-[#f8717e]' : 'text-[#38d99f]';
      const upnl = isFiniteNum(p.unrealized_pnl) ? Number(p.unrealized_pnl) : null;
      const pCls = upnl === null ? 'text-[#9fb0c5]' : (upnl >= 0 ? 'text-[#38d99f]' : 'text-[#f8717e]');
      return `<span class="font-mono"><span class="text-[#f1f5f9] font-semibold">${escapeHtml(base)}</span> <span class="${sCls}">${escapeHtml(side)}</span> <span class="${pCls}">${escapeHtml(formatSignedUsdCompact(upnl))}</span></span>`;
    });
    const extra = activePositions.length > 3 ? `<span class="text-[#7f91a8]">+${activePositions.length - 3}</span>` : '';
    summaryEl.innerHTML = `<span class="w-1.5 h-1.5 rounded-full bg-[#f0b429]" aria-hidden="true"></span><span class="text-[#f5c451] font-semibold">${activePositions.length} 持仓</span><span class="hidden sm:inline-flex items-center gap-1.5">${parts.join('<span class="text-[#324055]">·</span>')}${extra}</span>`;
  }

  function renderCockpitCards(container, list, positionsBySym) {
    if (!container) return;
    if (!list.length) {
      container.innerHTML = '<div class="col-span-full ledger-frame px-4 py-8 text-center text-xs text-[#9fb0c5]">当前筛选下无匹配标的，点击「全部」或按 <kbd class="px-1.5 py-0.5 bg-[#151c27] rounded-[3px] border border-[#283446] font-mono text-[#f1f5f9]">Esc</kbd> 恢复</div>';
      return;
    }
    const html = list.map((c) => {
      const sym = c.symbol;
      const safeSym = escapeHtml(sym);
      const tvSym = getTvSymbol(sym);
      const safeTvSym = escapeHtml(tvSym);
      const tv15Url = getTvUrl(tvSym, null, '15m');
      const tv1hUrl = getTvUrl(tvSym, null, '1h');
      const spec = getRegimeSpec(c.regime);
      const symPositions = positionsBySym && typeof positionsBySym.get === 'function' ? positionsBySym.get(sym) : null;
      const posStripHtml = buildCockpitPositionStripHtml(symPositions, safeSym, safeTvSym);

      const priceStr = escapeHtml(formatCryptoPrice(c.price));
      const chgCls = isFiniteNum(c.price_chg_24h)
        ? (c.price_chg_24h > 0 ? 'text-[#38d99f]' : (c.price_chg_24h < 0 ? 'text-[#f8717e]' : 'text-[#f1f5f9]'))
        : 'text-[#7f91a8]';
      const chgStr = escapeHtml(formatSignedPct(c.price_chg_24h, 2));
      const posPct = computePositionPct(c.price, c.low_24h, c.high_24h);
      const posWidth = posPct !== null ? posPct.toFixed(1) : '0.0';
      const posLabel = posPct !== null ? `${Math.round(posPct)}%` : '--';
      const posBarCol = getPosBarColor(posPct);
      const atrStr = isFiniteNum(c.atr_1h_pct) ? `${Number(c.atr_1h_pct).toFixed(2)}%` : '--';
      const beStr = isFiniteNum(c.atr_activation_pct) && isFiniteNum(c.atr_lock_pct)
        ? `+${Number(c.atr_activation_pct).toFixed(2)}% → +${Number(c.atr_lock_pct).toFixed(2)}%`
        : '--';
      const adxStr = isFiniteNum(c.adx_1h) ? Number(c.adx_1h).toFixed(1) : '--';
      const erStr = isFiniteNum(c.er_1h) ? Number(c.er_1h).toFixed(2) : '--';
      const frStr = escapeHtml(formatSignedPct(c.funding_rate_4h_pct, 4));
      const oiStr = isFiniteNum(c.open_interest_usd) ? formatBillionsOrMillions(c.open_interest_usd) : '--';

      return `<article class="cockpit-card ledger-frame ${spec.cardAccent} p-3.5 flex flex-col justify-between gap-2.5" data-cockpit-sym="${safeSym}">
        <div class="flex items-start justify-between gap-2">
          <div class="flex items-center gap-2 min-w-0">
            <button type="button" class="btn-preview-kline text-left" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="15m">
              <span class="text-base font-bold font-sans text-[#f1f5f9] tracking-tight">${escapeHtml(sym.replace(/USDT$/, ''))}</span><span class="text-[11px] font-mono text-[#7f91a8]">USDT</span>
            </button>
            <span class="${spec.badgeClass}" title="${escapeHtml(spec.actionHint)}">${spec.badgeText}</span>
          </div>
          <div class="text-right font-mono tabular-nums">
            <div class="cockpit-price text-base font-bold text-[#f1f5f9] leading-tight">$${priceStr}</div>
            <div class="flex items-center justify-end gap-1.5 mt-0.5">
              <span class="cockpit-chg text-[11px] font-semibold ${chgCls}">${chgStr}</span>
              <span class="inline-flex items-center gap-1" title="24h振幅分位 ${posLabel}">
                <span class="w-9 h-1 bg-[#1c2532] rounded-[1px] overflow-hidden inline-block"><span class="cockpit-pos-bar sym-pos-bar block h-full ${posBarCol}" style="width: ${posWidth}%"></span></span>
                <span class="cockpit-pos-text text-[10px] text-[#7f91a8]">${posLabel}</span>
              </span>
            </div>
          </div>
        </div>

        ${posStripHtml}

        <div class="flex items-center justify-between gap-2 border-y border-[#1c2532] py-2">
          <span class="text-[11px] font-sans text-[#7f91a8]">多周期方向</span>
          ${buildTimeframeMatrixHtml(c)}
        </div>

        <dl class="grid grid-cols-2 gap-x-3 gap-y-2 text-[11px] font-mono tabular-nums">
          <div>
            <dt class="font-sans text-[#7f91a8]">1h ATR / 自动保本</dt>
            <dd class="text-[#f1f5f9] font-semibold mt-0.5">${escapeHtml(atrStr)} <span class="text-[#8ab8ff] font-normal">${escapeHtml(beStr)}</span></dd>
          </div>
          <div class="text-right">
            <dt class="font-sans text-[#7f91a8]">流畅度 (ADX / ER)</dt>
            <dd class="text-[#f1f5f9] font-semibold mt-0.5">${escapeHtml(adxStr)} <span class="text-[#7f91a8]">/</span> ${escapeHtml(erStr)}</dd>
          </div>
          <div>
            <dt class="font-sans text-[#7f91a8]">4h 折算资费</dt>
            <dd class="cockpit-fr mt-0.5 ${getFundingClass(c.funding_rate_4h_pct)}">${frStr}</dd>
          </div>
          <div class="text-right">
            <dt class="font-sans text-[#7f91a8]">合约持仓量 OI</dt>
            <dd class="text-[#9fb0c5] mt-0.5">${escapeHtml(oiStr)}</dd>
          </div>
        </dl>

        <div class="flex items-center justify-between gap-1.5 pt-2 border-t border-[#1c2532]">
          <div class="flex items-center gap-1">
            <button type="button" class="btn-preview-kline row-micro-btn" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="15m">15m图</button>
            <button type="button" class="btn-preview-kline row-micro-btn" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="1h">1h图</button>
          </div>
          <div class="flex items-center gap-1">
            <a href="${escapeHtml(tv15Url)}" target="_blank" rel="noopener noreferrer" class="btn-primary-cobalt px-2 py-0.5 rounded-[3px] text-[11px] inline-flex items-center gap-1" title="在 TradingView 15m 画入场线"><span>TV 15m</span>${EXT_ARROW_SVG}</a>
            <a href="${escapeHtml(tv1hUrl)}" target="_blank" rel="noopener noreferrer" class="row-micro-btn" title="在 TradingView 1h 画防守线"><span>TV 1h</span>${EXT_ARROW_SVG}</a>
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
    const { animatePrice = false, prevPrice = undefined, prefersReducedMotion = false } = opts || {};
    const priceEl = card.querySelector('.cockpit-price');
    const chgEl = card.querySelector('.cockpit-chg');
    const frEl = card.querySelector('.cockpit-fr');
    const posBarEl = card.querySelector('.cockpit-pos-bar');
    const posTextEl = card.querySelector('.cockpit-pos-text');
    if (priceEl && isFiniteNum(c.price)) {
      if (animatePrice && prevPrice !== undefined && prevPrice !== c.price && !prefersReducedMotion) {
        triggerPriceFlash(priceEl, c.price > prevPrice);
      }
      setIfChanged(priceEl, 'textContent', '$' + formatCryptoPrice(c.price));
    }
    if (chgEl && isFiniteNum(c.price_chg_24h)) {
      setIfChanged(chgEl, 'textContent', formatSignedPct(c.price_chg_24h, 2));
      const chgCls = c.price_chg_24h > 0 ? 'text-[#38d99f]' : (c.price_chg_24h < 0 ? 'text-[#f8717e]' : 'text-[#f1f5f9]');
      setIfChanged(chgEl, 'className', `cockpit-chg text-[11px] font-semibold ${chgCls}`);
    }
    const posPct = computePositionPct(c.price, c.low_24h, c.high_24h);
    if (posBarEl && posPct !== null) {
      const nextWidth = posPct.toFixed(1) + '%';
      if (posBarEl.style && posBarEl.style.width !== nextWidth) posBarEl.style.width = nextWidth;
      setIfChanged(posBarEl, 'className', `cockpit-pos-bar sym-pos-bar block h-full ${getPosBarColor(posPct)}`);
    }
    if (posTextEl) {
      setIfChanged(posTextEl, 'textContent', posPct !== null ? `${Math.round(posPct)}%` : '--');
    }
    if (frEl && isFiniteNum(c.funding_rate_4h_pct)) {
      setIfChanged(frEl, 'textContent', formatSignedPct(c.funding_rate_4h_pct, 4));
      setIfChanged(frEl, 'className', `cockpit-fr mt-0.5 ${getFundingClass(c.funding_rate_4h_pct)}`);
    }
  }

  function extractRowRefs(rowEl) {
    return {
      rowEl,
      dirty: false,
      lastValues: null,
      rankEl: rowEl.querySelector('.sym-rank'),
      resBadgeEl: rowEl.querySelector('.sym-res-badge'),
      priceEl: rowEl.querySelector('.sym-price'),
      posBoxEl: rowEl.querySelector('.sym-pos-box'),
      posBarEl: rowEl.querySelector('.sym-pos-bar'),
      posTextEl: rowEl.querySelector('.sym-pos-text'),
      chgEl: rowEl.querySelector('.sym-chg'),
      volEl: rowEl.querySelector('.sym-vol'),
      fr4hEl: rowEl.querySelector('.sym-fr-4h'),
      frSettleEl: rowEl.querySelector('.sym-fr-settle'),
      durationEl: rowEl.querySelector('.sym-duration'),
    };
  }

  function renderTableRows(tableBody, list, rowRefsBySym) {
    if (!tableBody) return;
    rowRefsBySym.clear();
    selectedSymByMap.delete(rowRefsBySym);

    const emptyRowHtml = `
      <tr id="empty-search-row" class="hidden">
        <td colspan="11" class="py-12 text-center text-[#9fb0c5] font-sans">
          <div id="empty-state-title" class="text-sm font-semibold text-[#f1f5f9]">当前筛选下无匹配标的</div>
          <div id="empty-state-hint" class="text-xs text-[#7f91a8] mt-1">按 <kbd class="px-1.5 py-0.5 bg-[#151c27] rounded-[3px] border border-[#283446] font-mono text-[#9fb0c5]">Esc</kbd> 或点击重置恢复全部核心标的</div>
          <button type="button" id="btn-empty-reset-filter" class="retry-candidates-btn px-3 py-1.5 bg-[#151c27] hover:bg-[#1d2736] text-[#f1f5f9] rounded-[4px] border border-[#283446] hover:border-[#3b4d66] text-xs font-medium transition-colors">重置筛选</button>
        </td>
      </tr>`;

    const rowsHtml = list.map((c, idx) => {
      const sym = c.symbol;
      const safeSym = escapeHtml(sym);
      const tvSym = getTvSymbol(sym);
      const safeTvSym = escapeHtml(tvSym);
      const tv15Url = getTvUrl(tvSym, null, '15m');
      const tv1hUrl = getTvUrl(tvSym, null, '1h');
      const spec = getRegimeSpec(c.regime);

      const pStr = escapeHtml(formatCryptoPrice(c.price));
      const lowStr = escapeHtml(formatCryptoPrice(c.low_24h));
      const highStr = escapeHtml(formatCryptoPrice(c.high_24h));
      const posPct = computePositionPct(c.price, c.low_24h, c.high_24h);
      const posWidth = posPct !== null ? posPct.toFixed(1) : '0.0';
      const posLabel = posPct !== null ? `${Math.round(posPct)}%` : '--';
      const posBarCol = getPosBarColor(posPct);
      const posTitle = posPct !== null
        ? escapeHtml(`24h振幅区间: ${lowStr} ~ ${highStr} (现价分位: ${Math.round(posPct)}%)`)
        : '24h振幅区间缺失';

      const chgClass = isFiniteNum(c.price_chg_24h)
        ? (c.price_chg_24h > 0 ? 'text-[#38d99f] font-semibold' : (c.price_chg_24h < 0 ? 'text-[#f8717e] font-semibold' : 'text-[#f1f5f9] font-medium'))
        : 'text-[#7f91a8]';
      const chgText = escapeHtml(formatSignedPct(c.price_chg_24h, 2));
      const volStr = escapeHtml(formatBillionsOrMillions(c.volume_24h_usd));

      const validInterval = isValidFundingIntervalHours(c.funding_interval_hours);
      const fr4hStr = escapeHtml(formatSignedPct(c.funding_rate_4h_pct, 4));
      const frSettleStr = escapeHtml(formatSignedPct(c.funding_rate_pct, 4));
      const frColor = getFundingClass(c.funding_rate_4h_pct);
      const cycleBadge = buildIntervalBadge(c.funding_interval_hours);
      const showSettleNote = (!validInterval || c.funding_interval_hours !== 4) && isFiniteNum(c.funding_rate_pct);

      return `<tr class="${spec.rowClass}" data-sym="${safeSym}" data-tv-sym="${safeTvSym}">
        <td class="py-2.5 px-2 text-center text-[#7f91a8] font-mono tabular-nums text-[11px] sym-rank sticky-rank-col">${idx + 1}</td>
        <th scope="row" class="py-2 px-3 font-normal sticky-col" style="inset-inline-start: 2.25rem; min-width: 120px;">
          <div class="flex items-center gap-1.5" style="min-width: 0;">
            <button type="button" class="btn-preview-kline row-symbol-btn" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" title="预览 ${safeSym} K线图表">${formatTickerDisplayHtml(sym)}</button>
            <span class="${spec.badgeClass}" title="${escapeHtml(spec.actionHint)}">${spec.badgeText}</span>
          </div>
        </th>
        <td class="py-2 px-2.5 whitespace-nowrap font-sans col-actions">
          <div class="flex items-center gap-1">
            <a href="${escapeHtml(tv15Url)}" target="_blank" rel="noopener noreferrer" class="row-micro-btn" title="TradingView 15m 画入场线"><span>15m</span>${EXT_ARROW_SVG}</a>
            <a href="${escapeHtml(tv1hUrl)}" target="_blank" rel="noopener noreferrer" class="row-micro-btn" title="TradingView 1h 画防守线"><span>1h</span>${EXT_ARROW_SVG}</a>
            <button type="button" class="btn-copy-sym row-micro-btn" data-copy="${safeTvSym}" data-label="复制" title="复制 TV 代码 (${safeTvSym})">复制</button>
          </div>
        </td>
        <td class="py-2.5 px-2.5 whitespace-nowrap text-right">
          <div class="text-[#f1f5f9] font-mono tabular-nums font-semibold sym-price">${pStr}</div>
          <div class="sym-pos-box w-[76px] ml-auto mt-1 flex items-center justify-end gap-1.5 text-[10px]" title="${posTitle}">
            <div class="w-12 h-1 bg-[#1c2532] rounded-[1px] relative overflow-hidden">
              <div class="sym-pos-bar h-full ${posBarCol}" style="width: ${posWidth}%"></div>
            </div>
            <span class="sym-pos-text font-mono tabular-nums text-[10px] text-[#7f91a8] w-7 text-right">${posLabel}</span>
          </div>
        </td>
        <td class="py-2.5 px-2.5 font-mono tabular-nums sym-chg whitespace-nowrap text-right ${chgClass}">${chgText}</td>
        <td class="py-2.5 px-2.5 whitespace-nowrap text-right border-l border-[#1c2532]">${buildTimeframeMatrixHtml(c)}</td>
        <td class="py-2.5 px-2.5 whitespace-nowrap text-right border-l border-[#1c2532]">${buildAtrCellHtml(c)}</td>
        <td class="py-2.5 px-2.5 whitespace-nowrap text-right">${buildSmoothnessHtml(c)}</td>
        <td class="py-2.5 px-2.5 text-[#9fb0c5] font-mono tabular-nums sym-vol whitespace-nowrap text-right border-l border-[#1c2532]">${volStr}</td>
        <td class="py-2.5 px-2.5 sym-fr whitespace-nowrap text-right">
          <div class="inline-flex items-center justify-end gap-1">
            <span class="${frColor}">${fr4hStr}</span>
            ${cycleBadge}
          </div>
          <div class="text-[10px] text-[#7f91a8] font-mono tabular-nums sym-fr-settle mt-0.5${showSettleNote ? '' : ' hidden'}">${showSettleNote ? `单期 ${frSettleStr}` : ''}</div>
        </td>
        <td class="py-2.5 px-2.5 font-sans whitespace-nowrap text-right sym-duration border-l border-[#1c2532]">${buildDurationHtml(c)}</td>
      </tr>`;
    }).join('');

    tableBody.innerHTML = emptyRowHtml + rowsHtml;

    const candidateRows = tableBody.querySelectorAll('tr.candidate-row');
    for (let i = 0; i < candidateRows.length; i += 1) {
      const rowEl = candidateRows[i];
      const sym = rowEl.getAttribute('data-sym');
      if (!sym) continue;
      const refs = extractRowRefs(rowEl);
      const cand = list[i];
      if (cand && cand.symbol === sym) {
        refs.lastValues = {
          price: cand.price,
          low_24h: cand.low_24h,
          high_24h: cand.high_24h,
          price_chg_24h: cand.price_chg_24h,
          volume_24h_usd: cand.volume_24h_usd,
          funding_rate_4h_pct: cand.funding_rate_4h_pct,
          funding_rate_pct: cand.funding_rate_pct,
          funding_interval_hours: cand.funding_interval_hours,
        };
      }
      rowRefsBySym.set(sym, refs);
    }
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

  function syncRowDom(c, refs, opts) {
    if (!refs) return;
    const {
      animatePrice = false,
      prevPrice = undefined,
      flashBudget = null,
      prefersReducedMotion = false,
    } = opts || {};
    const last = refs.lastValues;

    if (isFiniteNum(c.price) && refs.priceEl) {
      if (animatePrice && prevPrice !== undefined && prevPrice !== c.price && !prefersReducedMotion) {
        if (!flashBudget || flashBudget.count < MAX_CONCURRENT_PRICE_FLASH) {
          if (flashBudget) flashBudget.count += 1;
          triggerPriceFlash(refs.priceEl, c.price > prevPrice);
        }
      }
      if (!last || last.price !== c.price) {
        setIfChanged(refs.priceEl, 'textContent', formatCryptoPrice(c.price));
      }
    }

    if (!last || last.price !== c.price || last.low_24h !== c.low_24h || last.high_24h !== c.high_24h) {
      const posPct = computePositionPct(c.price, c.low_24h, c.high_24h);
      if (refs.posBarEl && posPct !== null) {
        const nextWidth = posPct.toFixed(1) + '%';
        if (refs.posBarEl.style.width !== nextWidth) refs.posBarEl.style.width = nextWidth;
        setIfChanged(refs.posBarEl, 'className', `sym-pos-bar h-full ${getPosBarColor(posPct)}`);
      }
      if (refs.posTextEl) {
        setIfChanged(refs.posTextEl, 'textContent', posPct !== null ? `${Math.round(posPct)}%` : '--');
      }
    }

    if ((!last || last.price_chg_24h !== c.price_chg_24h) && isFiniteNum(c.price_chg_24h) && refs.chgEl) {
      setIfChanged(refs.chgEl, 'textContent', formatSignedPct(c.price_chg_24h, 2));
      const nextChgCls = c.price_chg_24h > 0
        ? 'text-[#38d99f] font-semibold'
        : (c.price_chg_24h < 0 ? 'text-[#f8717e] font-semibold' : 'text-[#f1f5f9] font-medium');
      setIfChanged(refs.chgEl, 'className', `py-2.5 px-2.5 font-mono tabular-nums sym-chg whitespace-nowrap text-right ${nextChgCls}`);
    }

    if ((!last || last.volume_24h_usd !== c.volume_24h_usd) && isFiniteNum(c.volume_24h_usd) && refs.volEl) {
      setIfChanged(refs.volEl, 'textContent', formatBillionsOrMillions(c.volume_24h_usd));
    }

    if (
      !last ||
      last.funding_rate_pct !== c.funding_rate_pct ||
      last.funding_rate_4h_pct !== c.funding_rate_4h_pct ||
      last.funding_interval_hours !== c.funding_interval_hours
    ) {
      const validInterval = isValidFundingIntervalHours(c.funding_interval_hours);
      if (refs.frSettleEl) {
        if ((!validInterval || c.funding_interval_hours !== 4) && isFiniteNum(c.funding_rate_pct)) {
          setIfChanged(refs.frSettleEl, 'textContent', `单期 ${formatSignedPct(c.funding_rate_pct, 4)}`);
          refs.frSettleEl.classList.remove('hidden');
        } else {
          setIfChanged(refs.frSettleEl, 'textContent', '');
          refs.frSettleEl.classList.add('hidden');
        }
      }
      if (refs.fr4hEl) {
        setIfChanged(refs.fr4hEl, 'textContent', isFiniteNum(c.funding_rate_4h_pct) ? formatSignedPct(c.funding_rate_4h_pct, 4) : '--');
        setIfChanged(refs.fr4hEl, 'className', getFundingClass(c.funding_rate_4h_pct));
      }
    }

    refs.lastValues = {
      price: c.price,
      low_24h: c.low_24h,
      high_24h: c.high_24h,
      price_chg_24h: c.price_chg_24h,
      volume_24h_usd: c.volume_24h_usd,
      funding_rate_4h_pct: c.funding_rate_4h_pct,
      funding_rate_pct: c.funding_rate_pct,
      funding_interval_hours: c.funding_interval_hours,
    };
    refs.dirty = false;
  }

  function applySortOrder({ tableBody, candidatesState, rowRefsBySym, sortColumn, sortAsc }) {
    if (!tableBody) return false;
    if (sortColumn) {
      candidatesState.sort((a, b) => {
        const valA = getSortMetric(a, sortColumn);
        const valB = getSortMetric(b, sortColumn);
        const okA = Number.isFinite(valA);
        const okB = Number.isFinite(valB);
        if (!okA && !okB) return a.originalOrder - b.originalOrder;
        if (!okA) return 1;
        if (!okB) return -1;
        const diff = sortAsc ? valA - valB : valB - valA;
        return diff !== 0 ? diff : a.originalOrder - b.originalOrder;
      });
    } else {
      candidatesState.sort((a, b) => a.originalOrder - b.originalOrder);
    }

    const visibleEntries = [];
    for (let i = 0; i < candidatesState.length; i += 1) {
      const c = candidatesState[i];
      const refs = rowRefsBySym.get(c.symbol);
      if (refs && refs.rowEl && refs.rowEl.style.display !== 'none') {
        visibleEntries.push({ c, refs });
      }
    }
    const hiddenOrderDirty = visibleEntries.length < candidatesState.length;

    const frag = global.document.createDocumentFragment();
    visibleEntries.forEach(({ refs }, i) => {
      frag.appendChild(refs.rowEl);
      setIfChanged(refs.rankEl, 'textContent', String(i + 1));
    });
    tableBody.appendChild(frag);
    return hiddenOrderDirty;
  }

  function matchesCandidateFilter(c, filterState) {
    const q = (filterState.searchQuery || '').trim().toUpperCase();
    if (q && !c.symbol.toUpperCase().includes(q)) return false;
    if (filterState.onlyFreshResonance && !c.is_actionable) return false;
    if (filterState.onlyHealthyFunding && !c.is_healthy_funding) return false;
    const zone = filterState.currentZone;
    if (zone === 'trend_long') return c.is_trend_long;
    if (zone === 'trend_short') return c.is_trend_short;
    if (zone === 'pullback') return c.is_pullback;
    if (zone === 'range') return c.is_range;
    return true;
  }

  function clearSelectedRowEl(rowEl) {
    if (!rowEl || typeof rowEl.removeAttribute !== 'function') return;
    rowEl.removeAttribute('data-selected');
    rowEl.removeAttribute('aria-selected');
  }

  function syncRowSelection(rowRefsBySym, sym, opts) {
    const scroll = Boolean(opts && opts.scroll);
    const hasTracked = selectedSymByMap.has(rowRefsBySym);
    const prevSym = hasTracked ? selectedSymByMap.get(rowRefsBySym) : null;

    let nextSelectedSym = null;
    if (sym) {
      const targetRefs = rowRefsBySym.get(sym);
      const targetRow = targetRefs && targetRefs.rowEl;
      if (targetRow && (!targetRow.style || targetRow.style.display !== 'none')) {
        nextSelectedSym = sym;
      }
    }

    if (hasTracked && prevSym && prevSym !== nextSelectedSym) {
      const prevRefs = rowRefsBySym.get(prevSym);
      if (prevRefs && prevRefs.rowEl) clearSelectedRowEl(prevRefs.rowEl);
    } else if (!hasTracked) {
      rowRefsBySym.forEach((refs, rowSym) => {
        if (rowSym !== nextSelectedSym && refs && refs.rowEl) clearSelectedRowEl(refs.rowEl);
      });
    }

    if (nextSelectedSym) {
      const nextRefs = rowRefsBySym.get(nextSelectedSym);
      const nextRow = nextRefs && nextRefs.rowEl;
      if (nextRow) {
        if (typeof nextRow.setAttribute === 'function') {
          nextRow.setAttribute('data-selected', 'true');
          nextRow.setAttribute('aria-selected', 'true');
        }
        if (scroll && typeof nextRow.scrollIntoView === 'function') {
          nextRow.scrollIntoView({ block: 'nearest' });
        }
      }
    }
    selectedSymByMap.set(rowRefsBySym, nextSelectedSym);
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

  function syncEmptySearchState(globalDoc, visibleCount, totalCount) {
    const emptyRow = globalDoc.getElementById('empty-search-row');
    if (!emptyRow) return;
    emptyRow.classList.toggle('hidden', visibleCount > 0);
    if (visibleCount > 0) return;
    const emptyTitleEl = globalDoc.getElementById('empty-state-title');
    const emptyHintEl = globalDoc.getElementById('empty-state-hint');
    const emptyResetBtn = globalDoc.getElementById('btn-empty-reset-filter');
    const isBackendEmpty = totalCount === 0;
    if (emptyTitleEl) {
      setIfChanged(emptyTitleEl, 'textContent', isBackendEmpty ? '观察池快照尚未生成' : '当前筛选下无匹配标的');
    }
    if (emptyHintEl) {
      emptyHintEl.innerHTML = isBackendEmpty
        ? '请先执行后台扫描生成观察池快照，或点击右上角「刷新」重试'
        : '按 <kbd class="px-1.5 py-0.5 bg-[#151c27] rounded-[3px] border border-[#283446] font-mono text-[#9fb0c5]">Esc</kbd> 或点击重置恢复全部核心标的';
    }
    if (emptyResetBtn && emptyResetBtn.classList) {
      emptyResetBtn.classList.toggle('hidden', isBackendEmpty);
    }
  }

  function collectNewlyEnteredResonance(list, prevMap, hasLoadedOnce) {
    const currentMap = new Map();
    const entered = [];
    for (let i = 0; i < list.length; i += 1) {
      const c = list[i];
      currentMap.set(c.symbol, c.regime);
      if (hasLoadedOnce && c.is_actionable && prevMap.get(c.symbol) !== c.regime) {
        entered.push(`${c.symbol.replace(/USDT$/, '')}(${getRegimeSpec(c.regime).badgeText})`);
      }
    }
    return { currentSet: currentMap, entered };
  }

  global.SecondLegCandidatesRender = Object.freeze({
    DEFAULT_HIGH_TURNOVER_THRESHOLD,
    isValidFundingIntervalHours,
    formatMillions: formatBillionsOrMillions,
    classifyCandidate,
    getSortMetric,
    updateKpiCards,
    renderCockpitCards,
    renderWatchlistPositionSummary,
    syncCockpitCardPrice,
    renderTableRows,
    syncRowDom,
    applySortOrder,
    matchesCandidateFilter,
    syncRowSelection,
    applyLiveTickerToCandidate,
    syncEmptySearchState,
    collectNewlyEnteredResonance,
  });
})(window);
