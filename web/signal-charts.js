(function (global) {
  'use strict';

  const Common = global.SecondLegCommon;
  const {
    KLINE_ICON_SVG = '',
    escapeHtml,
    isFiniteNum,
    formatCryptoPrice,
    formatSignedPct,
    formatBeijingTime,
  } = Common;

  const activeCharts = new Map();

  function formatCompactAxisPrice(val) {
    if (!Number.isFinite(val)) return '--';
    const abs = Math.abs(val);
    if (abs >= 1000) return '$' + Math.round(val).toLocaleString('en-US');
    if (abs >= 10) return '$' + Number(val.toFixed(1));
    return '$' + formatCryptoPrice(val);
  }

  function formatRelativeAge(tsMs, nowMs) {
    if (!Number.isFinite(tsMs) || !Number.isFinite(nowMs)) return '';
    const diffSec = Math.max(0, Math.floor((nowMs - tsMs) / 1000));
    if (diffSec < 60) return '刚刚';
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m前`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h前`;
    return `${Math.floor(diffSec / 86400)}d前`;
  }

  function analyzeSignalTrend(signals) {
    const list = Array.isArray(signals) ? signals : [];
    const longSeries = [];
    const shortSeries = [];

    for (let i = 0; i < list.length; i += 1) {
      const sig = list[i];
      if (!sig || typeof sig !== 'object') continue;
      const dir = String(sig.direction || '').toUpperCase();
      const price = Number(sig.price);
      const rawTs = Number(sig.timestamp);
      if (!Number.isFinite(price) || price <= 0 || !Number.isFinite(rawTs) || rawTs <= 0) continue;
      const x = rawTs < 1e11 ? rawTs * 1000 : rawTs;
      const point = {
        x,
        y: price,
        signal_type: String(sig.signal_type || 'FIVE_TF_RESONANCE').toUpperCase(),
        direction: dir,
        timestamp: rawTs < 1e11 ? rawTs : Math.floor(rawTs / 1000),
      };
      if (dir === 'LONG') {
        const prev = longSeries.length > 0 ? longSeries[longSeries.length - 1] : null;
        point.deltaPct = prev && prev.y > 0 ? ((price - prev.y) / prev.y) * 100 : null;
        longSeries.push(point);
      } else if (dir === 'SHORT') {
        const prev = shortSeries.length > 0 ? shortSeries[shortSeries.length - 1] : null;
        point.deltaPct = prev && prev.y > 0 ? ((price - prev.y) / prev.y) * 100 : null;
        shortSeries.push(point);
      }
    }

    const lastLong = longSeries.length > 0 ? longSeries[longSeries.length - 1] : null;
    const lastShort = shortSeries.length > 0 ? shortSeries[shortSeries.length - 1] : null;

    let badgeText = '';
    let badgeCls = '';
    let latestDir = null;
    let latestTsMs = null;
    if (lastLong && lastShort) {
      if (lastLong.x >= lastShort.x) {
        latestDir = 'LONG';
        latestTsMs = lastLong.x;
      } else {
        latestDir = 'SHORT';
        latestTsMs = lastShort.x;
      }
    } else if (lastLong) {
      latestDir = 'LONG';
      latestTsMs = lastLong.x;
    } else if (lastShort) {
      latestDir = 'SHORT';
      latestTsMs = lastShort.x;
    }

    if (latestDir === 'LONG' && longSeries.length >= 2 && lastLong) {
      const recentPrev = longSeries.slice(Math.max(0, longSeries.length - 5), longSeries.length - 1);
      const recentMax = Math.max(...recentPrev.map((p) => p.y));
      if (lastLong.y > recentMax) {
        badgeText = '做多新高 ↑';
        badgeCls = 'bg-[#22c58b]/15 text-[#38d99f] border-[#22c58b]/35';
      } else {
        badgeText = '做多钝化';
        badgeCls = 'bg-[#f0b429]/15 text-[#f5c451] border-[#f0b429]/35';
      }
    } else if (latestDir === 'SHORT' && shortSeries.length >= 2 && lastShort) {
      const recentPrev = shortSeries.slice(Math.max(0, shortSeries.length - 5), shortSeries.length - 1);
      const recentMin = Math.min(...recentPrev.map((p) => p.y));
      if (lastShort.y < recentMin) {
        badgeText = '做空新低 ↓';
        badgeCls = 'bg-[#f25565]/15 text-[#f8717e] border-[#f25565]/35';
      } else {
        badgeText = '做空钝化';
        badgeCls = 'bg-[#f0b429]/15 text-[#f5c451] border-[#f0b429]/35';
      }
    }

    return {
      longSeries,
      shortSeries,
      longCount: longSeries.length,
      shortCount: shortSeries.length,
      latestDir,
      latestTsMs,
      badgeText,
      badgeCls,
    };
  }

  function destroyAllCharts() {
    activeCharts.forEach((chart) => {
      if (chart && typeof chart.destroy === 'function') {
        chart.destroy();
      }
    });
    activeCharts.clear();
  }

  function renderSignalSeriesGrid(container, symbols, signalsBySym, opts) {
    if (!container) return;
    destroyAllCharts();

    const symList = Array.isArray(symbols) && symbols.length > 0 ? symbols : [];
    if (symList.length === 0) {
      container.innerHTML = '';
      return;
    }

    const {
      sideFilter = 'ALL',
      hours = 48,
      pricesBySym = null,
      nowMs = Date.now(),
      onSelectSignal = null,
    } = opts || {};
    const windowMs = Math.max(1, Number(hours) || 48) * 3600 * 1000;
    const axisMaxX = Number.isFinite(nowMs) ? nowMs : Date.now();
    const axisMinX = axisMaxX - windowMs;
    const rightPadMs = Math.round(windowMs * 0.025);
    const axisMidX = Math.round((axisMinX + axisMaxX) / 2);
    const showLong = sideFilter === 'ALL' || sideFilter === 'LONG';
    const showShort = sideFilter === 'ALL' || sideFilter === 'SHORT';

    const summaries = symList.map((sym) => {
      const raw = signalsBySym && typeof signalsBySym.get === 'function' ? signalsBySym.get(sym) : [];
      const curPrice = pricesBySym && typeof pricesBySym.get === 'function' ? pricesBySym.get(sym) : null;
      return { sym, analysis: analyzeSignalTrend(raw), curPrice };
    });

    container.innerHTML = summaries.map(({ sym, analysis }) => {
      const safeSym = escapeHtml(sym);
      const base = escapeHtml(sym.replace(/USDT$/, ''));
      const hasData = (showLong && analysis.longCount > 0) || (showShort && analysis.shortCount > 0);
      const badgeHtml = analysis.badgeText
        ? `<span class="px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono font-semibold ${analysis.badgeCls}">${escapeHtml(analysis.badgeText)}</span>`
        : '';
      const ageText = analysis.latestTsMs ? formatRelativeAge(analysis.latestTsMs, axisMaxX) : '';
      const isFresh = analysis.latestTsMs !== null && (axisMaxX - analysis.latestTsMs) <= 30 * 60 * 1000;
      const ageHtml = ageText
        ? `<span class="text-[10px] font-mono tabular-nums ${isFresh ? 'text-[#f1f5f9]' : 'text-[#7f91a8]'}" title="最近一次信号触发距今">${escapeHtml(ageText)}</span>`
        : '';
      const countHtml = `<span class="text-[11px] font-mono tabular-nums text-[#9fb0c5]"><span class="text-[#38d99f]">多 ${analysis.longCount}</span> <span class="text-[#324055]">·</span> <span class="text-[#f8717e]">空 ${analysis.shortCount}</span></span>`;
      const bodyHtml = hasData
        ? `<div class="relative h-[196px] w-full px-2 py-2"><canvas data-signal-chart-sym="${safeSym}" aria-label="${safeSym} 多空信号价格时序图"></canvas></div>`
        : `<div class="h-[196px] flex items-center justify-center text-xs font-mono text-[#7f91a8]">近 ${escapeHtml(String(hours))}h 暂无${sideFilter === 'LONG' ? '做多' : (sideFilter === 'SHORT' ? '做空' : '')}信号</div>`;

      return `<article class="ledger-frame overflow-hidden flex flex-col">
        <div class="flex items-center justify-between gap-2 px-3.5 py-2 bg-[#121822] border-b border-[#222b38]">
          <div class="flex items-center gap-2 min-w-0">
            <button type="button" class="btn-signal-open-kline sym-kline-trigger text-xs font-bold font-mono text-[#f1f5f9] hover:text-[#8ab8ff]" data-sym="${safeSym}" title="点击打开 ${safeSym} K 线图查看信号标记">
              <span>${base}</span>
              <span class="kline-affordance" aria-hidden="true">${KLINE_ICON_SVG}</span>
            </button>
            ${badgeHtml}
            ${ageHtml}
          </div>
          ${countHtml}
        </div>
        <div class="bg-[#0b0e13]">${bodyHtml}</div>
      </article>`;
    }).join('');

    const ChartCtor = global.Chart;
    if (typeof ChartCtor !== 'function') return;

    summaries.forEach(({ sym, analysis, curPrice }) => {
      const hasData = (showLong && analysis.longCount > 0) || (showShort && analysis.shortCount > 0);
      if (!hasData) return;
      const canvas = container.querySelector(`canvas[data-signal-chart-sym="${sym}"]`);
      if (!canvas) return;

      const datasets = [];
      if (showLong && analysis.longCount > 0) {
        datasets.push({
          label: '做多信号',
          data: analysis.longSeries,
          borderColor: '#22c58b',
          backgroundColor: 'rgba(34, 197, 139, 0.16)',
          pointBackgroundColor: '#22c58b',
          pointBorderColor: analysis.longSeries.map((pt) => (pt.signal_type === 'BREAKOUT_15M' ? '#f0b429' : '#0b0e13')),
          pointBorderWidth: analysis.longSeries.map((pt) => (pt.signal_type === 'BREAKOUT_15M' ? 2 : 1.2)),
          pointStyle: 'triangle',
          pointRadius: 5,
          pointHoverRadius: 7,
          borderWidth: 2,
          tension: 0.12,
          clip: false,
          fill: false,
        });
      }
      if (showShort && analysis.shortCount > 0) {
        datasets.push({
          label: '做空信号',
          data: analysis.shortSeries,
          borderColor: '#f25565',
          backgroundColor: 'rgba(242, 85, 101, 0.16)',
          pointBackgroundColor: '#f25565',
          pointBorderColor: analysis.shortSeries.map((pt) => (pt.signal_type === 'BREAKOUT_15M' ? '#f0b429' : '#0b0e13')),
          pointBorderWidth: analysis.shortSeries.map((pt) => (pt.signal_type === 'BREAKOUT_15M' ? 2 : 1.2)),
          pointStyle: 'triangle',
          pointRotation: 180,
          pointRadius: 5,
          pointHoverRadius: 7,
          borderWidth: 2,
          tension: 0.12,
          clip: false,
          fill: false,
        });
      }

      const validPrice = isFiniteNum(curPrice) && Number(curPrice) > 0 ? Number(curPrice) : null;
      const allY = datasets.flatMap((ds) => ds.data.map((p) => p.y));
      if (validPrice !== null) allY.push(validPrice);
      const minY = Math.min(...allY);
      const maxY = Math.max(...allY);
      const yPad = maxY > minY ? (maxY - minY) * 0.12 : Math.max(minY * 0.02, 1e-6);

      const livePricePlugin = {
        id: 'livePriceLine',
        beforeDatasetsDraw(chartInstance) {
          if (validPrice === null) return;
          const { ctx: c, chartArea, scales } = chartInstance;
          if (!chartArea || !scales || !scales.y) return;
          const yPos = scales.y.getPixelForValue(validPrice);
          if (!Number.isFinite(yPos) || yPos < chartArea.top - 2 || yPos > chartArea.bottom + 2) return;
          c.save();
          c.setLineDash([4, 4]);
          c.strokeStyle = 'rgba(138, 184, 255, 0.65)';
          c.lineWidth = 1.2;
          c.beginPath();
          c.moveTo(chartArea.left, yPos);
          c.lineTo(chartArea.right, yPos);
          c.stroke();
          c.setLineDash([]);
          c.font = 'bold 9px "JetBrains Mono", monospace';
          c.fillStyle = 'rgba(138, 184, 255, 0.72)';
          c.textAlign = 'left';
          c.textBaseline = yPos - chartArea.top < 14 ? 'top' : 'bottom';
          c.fillText('现价', chartArea.left + 4, yPos - chartArea.top < 14 ? yPos + 3 : yPos - 3);
          c.restore();
        },
        afterDraw(chartInstance) {
          if (validPrice === null) return;
          const { ctx: c, chartArea, scales, width } = chartInstance;
          if (!chartArea || !scales || !scales.y) return;
          const yPos = scales.y.getPixelForValue(validPrice);
          if (!Number.isFinite(yPos) || yPos < chartArea.top - 2 || yPos > chartArea.bottom + 2) return;
          c.save();
          const label = formatCompactAxisPrice(validPrice);
          c.font = 'bold 10px "JetBrains Mono", monospace';
          const padX = 4;
          const boxH = 15;
          const gutterW = Math.max(24, width - chartArea.right - 2);
          const textW = c.measureText(label).width;
          const boxW = Math.min(gutterW, Math.max(textW + padX * 2, gutterW - 1));
          const boxX = chartArea.right + 1;
          const halfH = boxH / 2;
          const centerY = Math.max(chartArea.top + halfH + 1, Math.min(chartArea.bottom - halfH - 1, yPos));
          const boxY = Math.round(centerY - halfH);
          c.fillStyle = '#15253d';
          c.fillRect(boxX, boxY, boxW, boxH);
          c.strokeStyle = 'rgba(138, 184, 255, 0.75)';
          c.lineWidth = 1;
          c.strokeRect(boxX + 0.5, boxY + 0.5, boxW - 1, boxH - 1);
          c.fillStyle = '#dbeafe';
          c.textAlign = 'left';
          c.textBaseline = 'middle';
          c.fillText(label, boxX + padX, boxY + boxH / 2 + 0.5);
          c.restore();
        },
      };

      const chart = new ChartCtor(canvas.getContext('2d'), {
        type: 'line',
        data: { datasets },
        plugins: [livePricePlugin],
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          interaction: { mode: 'nearest', intersect: false },
          onHover: (event, elements) => {
            const target = event && event.native && event.native.target;
            if (target && target.style) {
              target.style.cursor = elements && elements.length > 0 && typeof onSelectSignal === 'function' ? 'pointer' : 'default';
            }
          },
          onClick: (_event, elements) => {
            if (typeof onSelectSignal !== 'function' || !elements || !elements.length) return;
            const first = elements[0];
            const ds = datasets[first.datasetIndex];
            const pt = ds && ds.data ? ds.data[first.index] : null;
            if (pt) onSelectSignal(sym, pt);
          },
          plugins: {
            legend: { display: false },
            tooltip: {
              backgroundColor: 'rgba(16, 21, 29, 0.96)',
              borderColor: '#324055',
              borderWidth: 1,
              titleColor: '#f1f5f9',
              bodyColor: '#cbd5e1',
              titleFont: { family: '"JetBrains Mono", monospace', size: 11 },
              bodyFont: { family: '"JetBrains Mono", monospace', size: 11 },
              callbacks: {
                title: (items) => {
                  if (!items || !items.length) return '';
                  const pt = items[0].raw;
                  return `${sym} · ${formatBeijingTime(pt.x, { format: 'mdhm' })}`;
                },
                label: (item) => {
                  const pt = item.raw;
                  const isLong = pt.direction === 'LONG';
                  const kind = pt.signal_type === 'BREAKOUT_15M' ? '15m破位' : '五周期共振';
                  const lines = [`${isLong ? '▲ 做多' : '▼ 做空'} (${kind}): $${formatCryptoPrice(pt.y)}`];
                  if (isFiniteNum(pt.deltaPct)) {
                    const cont = isLong ? pt.deltaPct > 0 : pt.deltaPct < 0;
                    lines.push(`较上次${isLong ? '做多' : '做空'}: ${formatSignedPct(pt.deltaPct, 2)} (${cont ? '延续' : '钝化'})`);
                  }
                  return lines;
                },
              },
            },
          },
          scales: {
            x: {
              type: 'linear',
              min: axisMinX,
              max: axisMaxX + rightPadMs,
              grid: { color: '#18202c' },
              border: { color: '#222b38' },
              afterBuildTicks: (axis) => {
                axis.ticks = [
                  { value: axisMinX },
                  { value: axisMidX },
                  { value: axisMaxX },
                ];
              },
              ticks: {
                color: '#7f91a8',
                font: { family: '"JetBrains Mono", monospace', size: 10 },
                callback: (val) => {
                  const num = Number(val);
                  if (Math.abs(axisMaxX - num) < 120000) return '现在';
                  return formatBeijingTime(num, { format: 'mdhm' });
                },
              },
            },
            y: {
              position: 'right',
              suggestedMin: Math.max(0, minY - yPad),
              suggestedMax: maxY + yPad,
              afterFit: (scale) => {
                scale.width = Math.max(scale.width || 0, 56);
              },
              grid: { color: '#18202c' },
              border: { color: '#222b38' },
              ticks: {
                color: '#9fb0c5',
                maxTicksLimit: 5,
                font: { family: '"JetBrains Mono", monospace', size: 10 },
                callback: (val) => formatCompactAxisPrice(Number(val)),
              },
            },
          },
        },
      });
      activeCharts.set(sym, chart);
    });
  }

  global.SecondLegSignalCharts = Object.freeze({
    analyzeSignalTrend,
    formatCompactAxisPrice,
    formatRelativeAge,
    renderSignalSeriesGrid,
    destroyAllCharts,
  });
})(window);
