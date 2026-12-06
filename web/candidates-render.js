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

  const priceFlashTimers = new WeakMap();

  const REGIME_SPECS = {
    TREND_LONG: {
      badgeText: '流畅多头',
      badgeClass: 'inline-flex items-center px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#22c58b]/15 text-[#38d99f] border border-[#22c58b]/35',
      cardAccent: 'border-t-2 border-t-[#22c58b]',
      actionHint: '15m 下降线突破做多 · 1h 上升线防守',
    },
    TREND_SHORT: {
      badgeText: '流畅空头',
      badgeClass: 'inline-flex items-center px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#f25565]/15 text-[#f8717e] border border-[#f25565]/35',
      cardAccent: 'border-t-2 border-t-[#f25565]',
      actionHint: '15m 上升线跌破做空 · 1h 下降线防守',
    },
    PULLBACK_LONG: {
      badgeText: '多头回踩',
      badgeClass: 'inline-flex items-center px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#f0b429]/15 text-[#f5c451] border border-[#f0b429]/35',
      cardAccent: 'border-t-2 border-t-[#f0b429]',
      actionHint: '4h多头 / 1h回踩 · 画 15m 下降线等突破',
    },
    PULLBACK_SHORT: {
      badgeText: '空头反抽',
      badgeClass: 'inline-flex items-center px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-semibold bg-[#f0b429]/15 text-[#f5c451] border border-[#f0b429]/35',
      cardAccent: 'border-t-2 border-t-[#f0b429]',
      actionHint: '4h空头 / 1h反抽 · 画 15m 上升线等跌破',
    },
    RANGE: {
      badgeText: '震荡观望',
      badgeClass: 'inline-flex items-center px-1.5 py-0.5 rounded-[3px] text-[10px] font-sans font-medium bg-[#151c27] text-[#9fb0c5] border border-[#283446]',
      cardAccent: 'border-t-2 border-t-[#324055]',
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

  function formatSignedUsdCompact(val) {
    if (!isFiniteNum(val)) return '--';
    const num = Number(val);
    const absStr = Math.abs(num).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (num < 0) return '-$' + absStr;
    if (num > 0) return '+$' + absStr;
    return '$' + absStr;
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

  function getFundingColorClass(fr4h) {
    if (!isFiniteNum(fr4h)) return 'text-[#7f91a8]';
    const val = Number(fr4h);
    if (val <= -0.025) return 'text-[#f8717e] font-semibold';
    if (val >= 0.03) return 'text-[#f5c451] font-semibold';
    if (val < 0) return 'text-[#f8717e]';
    return 'text-[#9fb0c5]';
  }

  function getPosBarColor(posPct) {
    if (!isFiniteNum(posPct)) return 'bg-[#3b82f6]';
    if (posPct <= 25) return 'bg-[#22c58b]';
    if (posPct >= 75) return 'bg-[#f0b429]';
    return 'bg-[#3b82f6]';
  }

  function computePositionPct(p, low, high) {
    if (!isFiniteNum(p) || !isFiniteNum(low) || !isFiniteNum(high) || high <= low) return null;
    return Math.max(0, Math.min(100, ((p - low) / (high - low)) * 100));
  }

  function formatCompactDuration(c) {
    if (!isFiniteNum(c.regime_duration_hours) || Number(c.regime_duration_hours) < 0) return '';
    const hrs = Math.floor(Number(c.regime_duration_hours));
    if (hrs === 0) return '刚切换';
    if (hrs < 24) return `${hrs}h`;
    const days = Math.floor(hrs / 24);
    const rem = hrs % 24;
    return rem > 0 ? `${days}d${rem}h` : `${days}d`;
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
      return `<button type="button" class="btn-preview-kline inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono tabular-nums transition-colors ${cls}${dimCls}" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="${escapeHtml(label)}" title="${escapeHtml(titleStr)}">${escapeHtml(label)}${sym}</button>`;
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
    const dotCol = intervalLabel === '1h'
      ? 'bg-[#f0b429]'
      : (slope === 'ASC' ? 'bg-[#c084fc]' : 'bg-[#60a5fa]');
    const lineId = String(line.id || '');
    const proj = projectLogTrendlinePrice(line, nowMs);
    const dist = formatDrawingDistance(line, proj, currentPrice);
    let distHtml = '';
    let titleStr = `TV ${intervalLabel} ${slopeText}`;
    if (dist) {
      distHtml = `<span class="cockpit-tl-dist ${dist.cls}" data-tl-interval="${escapeHtml(intervalLabel)}" data-tl-id="${escapeHtml(lineId)}">${escapeHtml(dist.text)}</span>`;
      titleStr += ` · 当前投影 $${formatCryptoPrice(proj)} (${dist.text})，点击看图`;
    }
    return `<button type="button" class="btn-preview-kline cockpit-tl-chip inline-flex items-center gap-1.5 px-2 py-0.5 rounded-[3px] bg-[#151c27] hover:bg-[#1d2736] border border-[#283446] hover:border-[#3b4d66] text-[11px] font-mono tabular-nums text-[#f1f5f9] transition-colors" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="${escapeHtml(intervalLabel)}" title="${escapeHtml(titleStr)}">
      <span class="w-1.5 h-1.5 rounded-full ${dotCol}" aria-hidden="true"></span>
      <span>${escapeHtml(intervalLabel)} ${escapeHtml(slopeText)}</span>
      ${distHtml}
    </button>`;
  }

  function buildDrawingGroupHtml(lines, intervalLabel, currentPrice, safeSym, safeTvSym, nowMs) {
    if (!Array.isArray(lines) || lines.length === 0) {
      return buildDrawingChipHtml(null, intervalLabel, currentPrice, safeSym, safeTvSym, nowMs);
    }
    return lines.map((ln) => buildDrawingChipHtml(ln, intervalLabel, currentPrice, safeSym, safeTvSym, nowMs)).join('');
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

  function renderCockpitCards(container, list, positionsBySym, drawingsBySym, nowMs, resonanceBySym) {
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
      const spec = getRegimeSpec(c.regime);
      const symPositions = positionsBySym && typeof positionsBySym.get === 'function' ? positionsBySym.get(sym) : null;
      const symDrawings = drawingsBySym && typeof drawingsBySym.get === 'function' ? drawingsBySym.get(sym) : null;
      const symResonance = resonanceBySym && typeof resonanceBySym.get === 'function' ? resonanceBySym.get(sym) : null;
      const resState = symResonance && typeof symResonance.state === 'string' ? symResonance.state.toUpperCase() : 'NONE';
      const resBadgeHtml = resState === 'LONG'
        ? '<span class="px-1.5 py-0.5 rounded-[3px] text-[10px] font-mono font-semibold bg-[#22c58b]/20 text-[#38d99f] border border-[#22c58b]/45" title="4h/1h/15m/5m/1m 五周期 EMA(5/10) 全多共振">5周期多共振</span>'
        : (resState === 'SHORT'
          ? '<span class="px-1.5 py-0.5 rounded-[3px] text-[10px] font-mono font-semibold bg-[#f25565]/20 text-[#f8717e] border border-[#f25565]/45" title="4h/1h/15m/5m/1m 五周期 EMA(5/10) 全空共振">5周期空共振</span>'
          : '');
      const posStripHtml = buildCockpitPositionStripHtml(symPositions, safeSym, safeTvSym);

      const priceStr = escapeHtml(formatCryptoPrice(c.price));
      const chgCls = isFiniteNum(c.price_chg_24h)
        ? (c.price_chg_24h > 0 ? 'text-[#38d99f]' : (c.price_chg_24h < 0 ? 'text-[#f8717e]' : 'text-[#f1f5f9]'))
        : 'text-[#7f91a8]';
      const chgStr = escapeHtml(formatSignedPct(c.price_chg_24h, 2));
      const posPct = computePositionPct(c.price, c.low_24h, c.high_24h);
      const posWidth = posPct !== null ? posPct.toFixed(1) : '0.0';
      const posBarCol = getPosBarColor(posPct);
      const posTitle = posPct !== null
        ? `24h 振幅区间 $${formatCryptoPrice(c.low_24h)} ~ $${formatCryptoPrice(c.high_24h)}（现价分位 ${Math.round(posPct)}%）`
        : '24h 振幅区间';

      const durText = formatCompactDuration(c);
      const durTitle = c.regime_entry_time ? `状态进入时间: ${c.regime_entry_time}` : '';
      const durHtml = durText
        ? `<span class="text-[11px] font-mono tabular-nums text-[#7f91a8]" title="${escapeHtml(durTitle)}">${escapeHtml(durText)}</span>`
        : '';

      const atrStr = isFiniteNum(c.atr_1h_pct) ? `${Number(c.atr_1h_pct).toFixed(2)}%` : '--';
      const beStr = isFiniteNum(c.atr_activation_pct) && isFiniteNum(c.atr_lock_pct)
        ? `+${Number(c.atr_activation_pct).toFixed(1)}%→+${Number(c.atr_lock_pct).toFixed(1)}%`
        : '--';
      const adxStr = isFiniteNum(c.adx_1h) ? Number(c.adx_1h).toFixed(1) : '--';
      const erStr = isFiniteNum(c.er_1h) ? Number(c.er_1h).toFixed(2) : '--';
      const frStr = escapeHtml(formatSignedPct(c.funding_rate_4h_pct, 4));
      const frCol = getFundingColorClass(c.funding_rate_4h_pct);
      const oiStr = isFiniteNum(c.open_interest_usd) ? formatBillionsOrMillions(c.open_interest_usd) : '--';

      const lines15m = getIntervalLines(symDrawings, '15m');
      const lines1h = getIntervalLines(symDrawings, '1h');
      const tl15Html = buildDrawingGroupHtml(lines15m, '15m', c.price, safeSym, safeTvSym, tsNow);
      const tl1hHtml = buildDrawingGroupHtml(lines1h, '1h', c.price, safeSym, safeTvSym, tsNow);

      return `<article class="cockpit-card ledger-frame ${spec.cardAccent} p-4 flex flex-col justify-between gap-3.5" data-cockpit-sym="${safeSym}">
        <div>
          <div class="flex items-start justify-between gap-2">
            <div class="flex items-center gap-2 min-w-0 flex-wrap">
              <button type="button" class="btn-preview-kline text-left hover:opacity-85 transition-opacity" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="15m">
                <span class="text-lg font-bold font-sans text-[#f1f5f9] tracking-tight">${escapeHtml(sym.replace(/USDT$/, ''))}</span><span class="text-[11px] font-mono text-[#7f91a8]">USDT</span>
              </button>
              <span class="${spec.badgeClass}" title="${escapeHtml(spec.actionHint)}">${spec.badgeText}</span>
              ${resBadgeHtml}
              ${durHtml}
            </div>
            <div class="text-right font-mono tabular-nums shrink-0">
              <div class="cockpit-price text-xl font-bold text-[#f1f5f9] leading-tight tracking-tight">$${priceStr}</div>
              <div class="cockpit-chg text-xs font-semibold mt-0.5 ${chgCls}">${chgStr}</div>
            </div>
          </div>
          <div class="mt-2.5 h-[2px] w-full bg-[#1c2532] rounded-[1px] overflow-hidden" title="${escapeHtml(posTitle)}">
            <div class="cockpit-pos-bar sym-pos-bar h-full ${posBarCol}" style="width: ${posWidth}%"></div>
          </div>
        </div>

        ${posStripHtml}

        <div class="space-y-2.5">
          <div class="flex items-center justify-between gap-2 flex-wrap">
            ${buildTimeframeMatrixHtml(c, symResonance, safeSym, safeTvSym)}
            <div class="text-[11px] font-mono tabular-nums text-right" title="建仓锁定 1h ATR(14)% 自动计算动态保本激活与锁利线">
              <span class="text-[#9fb0c5]">ATR</span>
              <span class="text-[#f1f5f9] font-semibold ml-1">${escapeHtml(atrStr)}</span>
              <span class="text-[#8ab8ff] ml-1.5">${escapeHtml(beStr)}</span>
            </div>
          </div>

          <div class="flex items-center justify-between gap-2 flex-wrap px-2.5 py-1.5 rounded-[4px] bg-[#0e131b] border border-[#1c2532]">
            <div class="flex items-center gap-1.5 flex-wrap">${tl15Html}</div>
            <div class="flex items-center gap-1.5 flex-wrap">${tl1hHtml}</div>
          </div>
        </div>

        <div class="space-y-2.5">
          <div class="flex items-center justify-between gap-2 flex-wrap text-[11px] font-mono tabular-nums text-[#7f91a8]">
            <span>ADX ${escapeHtml(adxStr)} · ER ${escapeHtml(erStr)}</span>
            <span>资费 <span class="cockpit-fr ${frCol}">${frStr}</span> · OI ${escapeHtml(oiStr)}</span>
          </div>

          <div class="flex items-center justify-between gap-2 pt-2.5 border-t border-[#1c2532]">
            <div class="flex items-center gap-1.5">
              <button type="button" class="btn-preview-kline cockpit-btn" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="15m">15m图</button>
              <button type="button" class="btn-preview-kline cockpit-btn" data-sym="${safeSym}" data-tv-sym="${safeTvSym}" data-interval="1h">1h图</button>
            </div>
            <div class="flex items-center gap-1.5">
              <a href="${escapeHtml(tv15Url)}" target="_blank" rel="noopener noreferrer" class="cockpit-btn cockpit-btn-tv" title="在 TradingView 15m 画入场线"><span>TV 15m</span>${EXT_ARROW_SVG}</a>
              <a href="${escapeHtml(tv1hUrl)}" target="_blank" rel="noopener noreferrer" class="cockpit-btn cockpit-btn-tv" title="在 TradingView 1h 画防守线"><span>TV 1h</span>${EXT_ARROW_SVG}</a>
            </div>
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
    const frEl = card.querySelector('.cockpit-fr');
    const posBarEl = card.querySelector('.cockpit-pos-bar');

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
    const posPct = computePositionPct(c.price, c.low_24h, c.high_24h);
    if (posBarEl && posPct !== null) {
      const nextWidth = posPct.toFixed(1) + '%';
      if (posBarEl.style && posBarEl.style.width !== nextWidth) posBarEl.style.width = nextWidth;
      setIfChanged(posBarEl, 'className', `cockpit-pos-bar sym-pos-bar h-full ${getPosBarColor(posPct)}`);
    }
    if (frEl && isFiniteNum(c.funding_rate_4h_pct)) {
      setIfChanged(frEl, 'textContent', formatSignedPct(c.funding_rate_4h_pct, 4));
      setIfChanged(frEl, 'className', `cockpit-fr ${getFundingColorClass(c.funding_rate_4h_pct)}`);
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
    isValidFundingIntervalHours,
    formatMillions: formatBillionsOrMillions,
    classifyCandidate,
    projectLogTrendlinePrice,
    renderCockpitCards,
    renderWatchlistPositionSummary,
    syncCockpitCardPrice,
    applyLiveTickerToCandidate,
    collectNewlyEnteredResonance,
  });
})(window);
