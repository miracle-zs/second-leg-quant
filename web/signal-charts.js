(function (global) {
  'use strict';

  const Common = global.SecondLegCommon;
  const {
    escapeHtml,
    isFiniteNum,
    formatCryptoPrice,
    formatSignedPct,
    formatBeijingTime,
  } = Common;

  const activeCharts = new Map();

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
    const prevLong = longSeries.length > 1 ? longSeries[longSeries.length - 2] : null;
    const lastShort = shortSeries.length > 0 ? shortSeries[shortSeries.length - 1] : null;
    const prevShort = shortSeries.length > 1 ? shortSeries[shortSeries.length - 2] : null;

    let badgeText = '';
    let badgeCls = '';
    let latestDir = null;
    if (lastLong && lastShort) {
      latestDir = lastLong.x >= lastShort.x ? 'LONG' : 'SHORT';
    } else if (lastLong) {
      latestDir = 'LONG';
    } else if (lastShort) {
      latestDir = 'SHORT';
    }

    if (latestDir === 'LONG' && prevLong && lastLong) {
      if (lastLong.y > prevLong.y) {
        badgeText = '做多抬高 ↑';
        badgeCls = 'bg-[#22c58b]/15 text-[#38d99f] border-[#22c58b]/35';
      } else {
        badgeText = '做多钝化';
        badgeCls = 'bg-[#f0b429]/15 text-[#f5c451] border-[#f0b429]/35';
      }
    } else if (latestDir === 'SHORT' && prevShort && lastShort) {
      if (lastShort.y < prevShort.y) {
        badgeText = '做空走低 ↓';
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

    const { sideFilter = 'ALL', hours = 48 } = opts || {};
    const showLong = sideFilter === 'ALL' || sideFilter === 'LONG';
    const showShort = sideFilter === 'ALL' || sideFilter === 'SHORT';

    const summaries = symList.map((sym) => {
      const raw = signalsBySym && typeof signalsBySym.get === 'function' ? signalsBySym.get(sym) : [];
      return { sym, analysis: analyzeSignalTrend(raw) };
    });

    container.innerHTML = summaries.map(({ sym, analysis }) => {
      const safeSym = escapeHtml(sym);
      const base = escapeHtml(sym.replace(/USDT$/, ''));
      const hasData = (showLong && analysis.longCount > 0) || (showShort && analysis.shortCount > 0);
      const badgeHtml = analysis.badgeText
        ? `<span class="px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono font-semibold ${analysis.badgeCls}">${escapeHtml(analysis.badgeText)}</span>`
        : '';
      const countHtml = `<span class="text-[11px] font-mono tabular-nums text-[#9fb0c5]"><span class="text-[#38d99f]">多 ${analysis.longCount}</span> <span class="text-[#324055]">·</span> <span class="text-[#f8717e]">空 ${analysis.shortCount}</span></span>`;
      const bodyHtml = hasData
        ? `<div class="relative h-[196px] w-full px-2 py-2"><canvas data-signal-chart-sym="${safeSym}" aria-label="${safeSym} 多空信号价格时序图"></canvas></div>`
        : `<div class="h-[196px] flex items-center justify-center text-xs font-mono text-[#7f91a8]">近 ${escapeHtml(String(hours))}h 暂无${sideFilter === 'LONG' ? '做多' : (sideFilter === 'SHORT' ? '做空' : '')}信号</div>`;

      return `<article class="ledger-frame overflow-hidden flex flex-col">
        <div class="flex items-center justify-between gap-2 px-3.5 py-2 bg-[#121822] border-b border-[#222b38]">
          <div class="flex items-center gap-2 min-w-0">
            <span class="text-xs font-bold font-mono text-[#f1f5f9]">${base}</span>
            ${badgeHtml}
          </div>
          ${countHtml}
        </div>
        <div class="bg-[#0b0e13]">${bodyHtml}</div>
      </article>`;
    }).join('');

    const ChartCtor = global.Chart;
    if (typeof ChartCtor !== 'function') return;

    summaries.forEach(({ sym, analysis }) => {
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
          fill: false,
        });
      }

      const allPts = datasets.flatMap((ds) => ds.data);
      const minX = Math.min(...allPts.map((p) => p.x));
      const maxX = Math.max(...allPts.map((p) => p.x));
      const xPad = maxX > minX ? Math.round((maxX - minX) * 0.06) : 1800000;

      const chart = new ChartCtor(canvas.getContext('2d'), {
        type: 'line',
        data: { datasets },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          interaction: { mode: 'nearest', intersect: false },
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
                    lines.push(`较上次${isLong ? '做多' : '做空'}: ${formatSignedPct(pt.deltaPct, 2)} (${cont ? '趋势延续' : '动能钝化'})`);
                  }
                  return lines;
                },
              },
            },
          },
          scales: {
            x: {
              type: 'linear',
              min: minX - xPad,
              max: maxX + xPad,
              grid: { color: '#18202c' },
              border: { color: '#222b38' },
              ticks: {
                color: '#7f91a8',
                maxTicksLimit: 4,
                font: { family: '"JetBrains Mono", monospace', size: 10 },
                callback: (val) => formatBeijingTime(Number(val), { format: 'mdhm' }),
              },
            },
            y: {
              position: 'right',
              grid: { color: '#18202c' },
              border: { color: '#222b38' },
              ticks: {
                color: '#9fb0c5',
                maxTicksLimit: 5,
                font: { family: '"JetBrains Mono", monospace', size: 10 },
                callback: (val) => '$' + formatCryptoPrice(Number(val)),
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
    renderSignalSeriesGrid,
    destroyAllCharts,
  });
})(window);
