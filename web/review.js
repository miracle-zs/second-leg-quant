(function (global) {
  'use strict';

  const Common = global.SecondLegCommon;
  const {
    escapeHtml,
    isFiniteNum,
    formatCryptoPrice,
    formatSignedPct,
  } = Common;

  function formatSignedUsd(val) {
    if (!isFiniteNum(val)) return '--';
    const num = Number(val);
    const absStr = Math.abs(num).toLocaleString('en-US', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    if (num > 0) return `+$${absStr}`;
    if (num < 0) return `-$${absStr}`;
    return `$${absStr}`;
  }

  let allReviews = [];
  let scoreTrend = [];
  let signalsCache = [];
  let drawingsCache = {};
  let activeDate = null;
  let onlyLowScore = false;
  let trendChartInstance = null;

  function gradeMeta(grade) {
    const g = String(grade || '').toUpperCase();
    if (g === 'S') {
      return {
        grade: 'S',
        badgeCls: 'bg-[#38d99f]/15 text-[#38d99f] border-[#38d99f]/45',
        accentHex: '#38d99f',
      };
    }
    if (g === 'A') {
      return {
        grade: 'A',
        badgeCls: 'bg-[#22c58b]/15 text-[#22c58b] border-[#22c58b]/40',
        accentHex: '#22c58b',
      };
    }
    if (g === 'B') {
      return {
        grade: 'B',
        badgeCls: 'bg-[#5c9eff]/15 text-[#8ab8ff] border-[#5c9eff]/40',
        accentHex: '#8ab8ff',
      };
    }
    if (g === 'C') {
      return {
        grade: 'C',
        badgeCls: 'bg-[#f0b429]/15 text-[#f5c451] border-[#f0b429]/40',
        accentHex: '#f0b429',
      };
    }
    return {
      grade: g || 'D',
      badgeCls: 'bg-[#f25565]/15 text-[#f8717e] border-[#f25565]/40',
      accentHex: '#f25565',
    };
  }

  function formatDateWithWeekday(dateStr) {
    if (!dateStr) return '--';
    const d = new Date(`${dateStr}T12:00:00+08:00`);
    if (Number.isNaN(d.getTime())) return String(dateStr);
    const weekdays = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
    return `${dateStr} · ${weekdays[d.getUTCDay()]}`;
  }

  function getFilteredReviews() {
    if (!onlyLowScore) return allReviews;
    return allReviews.filter((r) => Number(r.total_score) < 70);
  }

  function renderOverview(stats) {
    const countEl = global.document.getElementById('kpi-review-count');
    const avgScoreEl = global.document.getElementById('kpi-avg-score');
    const avgGradeEl = global.document.getElementById('kpi-avg-grade');
    const latestScoreEl = global.document.getElementById('kpi-latest-score');
    const latestGradeEl = global.document.getElementById('kpi-latest-grade');
    const latestMetaEl = global.document.getElementById('kpi-latest-meta');

    const count = stats && isFiniteNum(stats.count) ? Number(stats.count) : allReviews.length;
    if (countEl) countEl.textContent = `${count} 天`;

    if (avgScoreEl && stats && isFiniteNum(stats.avg_score)) {
      const avg = Number(stats.avg_score);
      const avgGrade = avg >= 90 ? 'S' : (avg >= 80 ? 'A' : (avg >= 70 ? 'B' : (avg >= 60 ? 'C' : 'D')));
      const gm = gradeMeta(avgGrade);
      avgScoreEl.textContent = avg.toFixed(1);
      if (avgGradeEl) {
        avgGradeEl.textContent = gm.grade;
        avgGradeEl.className = `px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono font-semibold ${gm.badgeCls}`;
      }
    } else if (avgScoreEl) {
      avgScoreEl.textContent = '--';
      if (avgGradeEl) avgGradeEl.className = 'hidden';
    }

    const latest = allReviews[0] || null;
    if (latest && latestScoreEl) {
      const gm = gradeMeta(latest.grade);
      latestScoreEl.textContent = String(latest.total_score);
      if (latestGradeEl) {
        latestGradeEl.textContent = gm.grade;
        latestGradeEl.className = `px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono font-semibold ${gm.badgeCls}`;
      }
      const m = latest.metrics || {};
      const pnlStr = isFiniteNum(m.net_pnl) ? formatSignedUsd(Number(m.net_pnl)) : '--';
      const pnlCls = isFiniteNum(m.net_pnl) && Number(m.net_pnl) >= 0 ? 'text-[#38d99f]' : 'text-[#f8717e]';
      if (latestMetaEl) {
        latestMetaEl.innerHTML = `${escapeHtml(latest.review_date)} · 净盈亏 <span class="${pnlCls}">${escapeHtml(pnlStr)}</span>`;
      }
    } else if (latestScoreEl) {
      latestScoreEl.textContent = '--';
      if (latestGradeEl) latestGradeEl.className = 'hidden';
      if (latestMetaEl) latestMetaEl.textContent = '--';
    }
  }

  function renderTrendChart() {
    const canvas = global.document.getElementById('review-trend-chart');
    if (!canvas || typeof global.Chart !== 'function') return;
    if (trendChartInstance && typeof trendChartInstance.destroy === 'function') {
      trendChartInstance.destroy();
      trendChartInstance = null;
    }
    if (!Array.isArray(scoreTrend) || scoreTrend.length === 0) return;

    const labels = scoreTrend.map((p) => String(p.review_date || '').slice(5));
    const scores = scoreTrend.map((p) => Number(p.total_score));
    const pnls = scoreTrend.map((p) => (isFiniteNum(p.net_pnl) ? Number(p.net_pnl) : 0));

    trendChartInstance = new global.Chart(canvas.getContext('2d'), {
      data: {
        labels,
        datasets: [
          {
            type: 'line',
            label: '纪律评分',
            data: scores,
            yAxisID: 'yScore',
            borderColor: '#f0b429',
            backgroundColor: '#f0b429',
            pointRadius: 3.5,
            pointHoverRadius: 5,
            borderWidth: 2,
            tension: 0.18,
          },
          {
            type: 'bar',
            label: '当日净盈亏 (U)',
            data: pnls,
            yAxisID: 'yPnl',
            backgroundColor: pnls.map((v) => (v >= 0 ? 'rgba(34, 197, 139, 0.45)' : 'rgba(242, 85, 101, 0.45)')),
            borderColor: pnls.map((v) => (v >= 0 ? '#22c58b' : '#f25565')),
            borderWidth: 1,
            barPercentage: 0.45,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: 'rgba(16, 21, 29, 0.96)',
            borderColor: '#324055',
            borderWidth: 1,
            titleFont: { family: '"JetBrains Mono", monospace', size: 11 },
            bodyFont: { family: '"JetBrains Mono", monospace', size: 11 },
          },
        },
        scales: {
          x: {
            grid: { color: '#18202c' },
            border: { color: '#222b38' },
            ticks: { color: '#7f91a8', font: { family: '"JetBrains Mono", monospace', size: 10 } },
          },
          yScore: {
            type: 'linear',
            position: 'left',
            min: 0,
            max: 100,
            grid: { color: '#18202c' },
            border: { color: '#222b38' },
            ticks: { color: '#f5c451', stepSize: 25, font: { family: '"JetBrains Mono", monospace', size: 10 } },
          },
          yPnl: {
            type: 'linear',
            position: 'right',
            grid: { drawOnChartArea: false },
            border: { color: '#222b38' },
            ticks: {
              color: '#9fb0c5',
              maxTicksLimit: 4,
              font: { family: '"JetBrains Mono", monospace', size: 10 },
              callback: (val) => `${Number(val) >= 0 ? '+' : ''}${Math.round(Number(val))}`,
            },
          },
        },
      },
    });
  }

  function renderDateList() {
    const listEl = global.document.getElementById('review-date-list');
    if (!listEl) return;
    const filtered = getFilteredReviews();
    if (filtered.length === 0) {
      listEl.innerHTML = `<div class="px-4 py-8 text-center text-xs text-[#7f91a8]">${
        onlyLowScore ? '暂无低于 70 分的复盘记录' : '暂无复盘归档记录，请在对话中让 AI 复盘当日操作'
      }</div>`;
      return;
    }

    listEl.innerHTML = filtered.map((r) => {
      const isSelected = r.review_date === activeDate;
      const gm = gradeMeta(r.grade);
      const m = r.metrics || {};
      const pnlVal = isFiniteNum(m.net_pnl) ? Number(m.net_pnl) : null;
      const pnlCls = pnlVal === null ? 'text-[#9fb0c5]' : (pnlVal >= 0 ? 'text-[#38d99f]' : 'text-[#f8717e]');
      const pnlText = pnlVal === null ? '--' : formatSignedUsd(pnlVal);
      const ordersText = isFiniteNum(m.orders_count) && Number(m.orders_count) > 0 ? `下单 ${Number(m.orders_count)} 笔` : '';
      const tradesText = isFiniteNum(m.trades_count) ? `结算 ${Number(m.trades_count)} 轮` : '';
      const wrText = isFiniteNum(m.win_rate_pct) ? `胜率 ${Number(m.win_rate_pct).toFixed(0)}%` : '';
      const metaSub = [ordersText || tradesText, wrText].filter(Boolean).join(' · ') || '空仓观察日';

      return `<button type="button" data-review-date="${escapeHtml(r.review_date)}" class="review-date-btn w-full text-left px-3.5 py-2.5 flex flex-col gap-1 transition-colors border-l-2 ${
        isSelected
          ? 'bg-[#151e2b] border-[#f0b429]'
          : 'bg-transparent border-transparent hover:bg-[#121822]'
      }">
        <div class="flex items-center justify-between gap-2">
          <span class="font-mono text-xs font-bold tabular-nums text-[#f1f5f9]">${escapeHtml(r.review_date)}</span>
          <div class="flex items-center gap-1.5">
            <span class="font-mono text-xs font-bold tabular-nums text-[#f1f5f9]">${escapeHtml(String(r.total_score))}分</span>
            <span class="px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono font-bold ${gm.badgeCls}">${escapeHtml(gm.grade)}</span>
          </div>
        </div>
        <div class="flex items-center justify-between gap-2 text-[11px] font-mono tabular-nums">
          <span class="text-[#7f91a8] font-sans">${escapeHtml(metaSub)}</span>
          <span class="${pnlCls}">${escapeHtml(pnlText)}</span>
        </div>
      </button>`;
    }).join('');
  }

  function renderDetailPanel() {
    const panel = global.document.getElementById('review-detail-panel');
    if (!panel) return;
    const filtered = getFilteredReviews();
    const current = filtered.find((r) => r.review_date === activeDate) || filtered[0] || null;
    if (!current) {
      panel.innerHTML = `<div class="ledger-frame px-6 py-14 text-center text-xs text-[#7f91a8]">当前筛选条件下没有可展示的复盘报告。</div>`;
      return;
    }
    activeDate = current.review_date;

    const gm = gradeMeta(current.grade);
    const m = current.metrics || {};
    const pnlVal = isFiniteNum(m.net_pnl) ? Number(m.net_pnl) : null;
    const realizedVal = isFiniteNum(m.realized_pnl) ? Number(m.realized_pnl) : null;
    const feeVal = isFiniteNum(m.fee) ? Number(m.fee) : null;
    const pnlCls = pnlVal === null ? 'text-[#f1f5f9]' : (pnlVal >= 0 ? 'text-[#38d99f]' : 'text-[#f8717e]');

    const scoreOrder = [
      { key: 'entry_signal', fallbackLabel: '入场信号匹配度' },
      { key: 'risk_discipline', fallbackLabel: '风控与止损执行' },
      { key: 'atr_management', fallbackLabel: '持仓与 ATR 保本' },
      { key: 'position_sizing', fallbackLabel: '仓位与交易频次' },
    ];
    const scoresMap = current.scores || {};
    const scoreCardsHtml = scoreOrder.map(({ key, fallbackLabel }) => {
      const dim = scoresMap[key] || { label: fallbackLabel, score: 0, max: 25, note: '' };
      const score = Number(dim.score || 0);
      const max = Math.max(1, Number(dim.max || 25));
      const pct = Math.max(0, Math.min(100, (score / max) * 100));
      const barCls = pct >= 80 ? 'bg-[#22c58b]' : (pct >= 60 ? 'bg-[#f0b429]' : 'bg-[#f25565]');
      const valCls = pct >= 80 ? 'text-[#38d99f]' : (pct >= 60 ? 'text-[#f5c451]' : 'text-[#f8717e]');
      return `<div class="ledger-cell px-4 py-3 flex flex-col justify-between gap-2">
        <div class="flex items-center justify-between gap-2">
          <span class="text-xs font-medium text-[#cbd5e1]">${escapeHtml(dim.label || fallbackLabel)}</span>
          <span class="font-mono text-xs font-bold tabular-nums ${valCls}">${score}<span class="text-[#647894] font-normal">/${max}</span></span>
        </div>
        <div class="h-1.5 w-full rounded-[2px] bg-[#192231] overflow-hidden">
          <div class="h-full ${barCls}" style="width: ${pct.toFixed(0)}%"></div>
        </div>
        <p class="text-[11px] leading-relaxed text-[#9fb0c5]">${escapeHtml(dim.note || '--')}</p>
      </div>`;
    }).join('');

    const highlights = Array.isArray(current.highlights) ? current.highlights : [];
    const mistakes = Array.isArray(current.mistakes) ? current.mistakes : [];
    const tradeNotes = Array.isArray(current.trade_notes) ? current.trade_notes : [];
    const actionItems = Array.isArray(current.action_items) ? current.action_items : [];

    const verdictMeta = {
      GOOD: { label: '守纪', cls: 'bg-[#22c58b]/15 text-[#38d99f] border-[#22c58b]/35' },
      WARN: { label: '瑕疵', cls: 'bg-[#f0b429]/15 text-[#f5c451] border-[#f0b429]/35' },
      BAD: { label: '违规', cls: 'bg-[#f25565]/15 text-[#f8717e] border-[#f25565]/35' },
      NEUTRAL: { label: '中性', cls: 'bg-[#192231] text-[#9fb0c5] border-[#283446]' },
    };

    const tradesHtml = tradeNotes.length > 0
      ? `<div class="overflow-x-auto custom-scrollbar">
          <table class="w-full text-left border-collapse min-w-[720px]">
            <thead class="text-[11px] text-[#9fb0c5] bg-[#0e131b] border-b border-[#222b38]">
              <tr>
                <th class="px-3.5 py-2 font-medium">单号 / 时段</th>
                <th class="px-3 py-2 font-medium">标的 / 方向</th>
                <th class="px-3 py-2 font-medium text-right">开仓 → 平仓价</th>
                <th class="px-3 py-2 font-medium text-right">净盈亏</th>
                <th class="px-3 py-2 font-medium">执行评价</th>
                <th class="px-3.5 py-2 font-medium">复盘点评</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[#1c2532] text-xs">
              ${tradeNotes.map((t) => {
                const vm = verdictMeta[String(t.verdict || 'NEUTRAL').toUpperCase()] || verdictMeta.NEUTRAL;
                const isLong = String(t.side || '').toUpperCase() === 'LONG';
                const sideCls = isLong ? 'text-[#38d99f] bg-[#22c58b]/10 border-[#22c58b]/30' : 'text-[#f8717e] bg-[#f25565]/10 border-[#f25565]/30';
                const np = isFiniteNum(t.net_pnl) ? Number(t.net_pnl) : null;
                const npCls = np === null ? 'text-[#9fb0c5]' : (np >= 0 ? 'text-[#38d99f]' : 'text-[#f8717e]');
                const npStr = np === null ? '--' : formatSignedUsd(np);
                const pctStr = isFiniteNum(t.pnl_pct) ? ` (${formatSignedPct(Number(t.pnl_pct), 2)})` : '';
                const entryP = isFiniteNum(t.entry_price) ? `$${formatCryptoPrice(Number(t.entry_price))}` : '--';
                const exitP = isFiniteNum(t.exit_price) ? `$${formatCryptoPrice(Number(t.exit_price))}` : '--';
                const timeRange = [t.entry_time ? t.entry_time.slice(11, 16) : '', t.closed_at ? t.closed_at.slice(11, 16) : ''].filter(Boolean).join('→');
                const tagStr = t.tag ? `${vm.label} · ${t.tag}` : vm.label;
                return `<tr class="hover:bg-[#121822]/80">
                  <td class="px-3.5 py-2.5 font-mono tabular-nums text-[11px] text-[#9fb0c5]">
                    <div class="text-[#cbd5e1] font-semibold">${escapeHtml(t.order_no || '--')}</div>
                    <div>${escapeHtml(timeRange || '--')}</div>
                  </td>
                  <td class="px-3 py-2.5">
                    <div class="flex items-center gap-1.5">
                      <button type="button" class="btn-review-kline font-mono font-bold text-[#f1f5f9] hover:text-[#8ab8ff] transition-colors" data-sym="${escapeHtml(t.symbol)}" title="查看 ${escapeHtml(t.symbol)} K线与信号点">${escapeHtml(t.symbol)}</button>
                      <span class="px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono ${sideCls}">${escapeHtml(t.side)}</span>
                    </div>
                  </td>
                  <td class="px-3 py-2.5 text-right font-mono tabular-nums text-[11px] text-[#cbd5e1]">${escapeHtml(entryP)} → ${escapeHtml(exitP)}</td>
                  <td class="px-3 py-2.5 text-right font-mono tabular-nums font-semibold ${npCls}">${escapeHtml(npStr)}${escapeHtml(pctStr)}</td>
                  <td class="px-3 py-2.5"><span class="px-1.5 py-0.5 rounded-[3px] border text-[10px] font-mono ${vm.cls}">${escapeHtml(tagStr)}</span></td>
                  <td class="px-3.5 py-2.5 text-[#cbd5e1] leading-relaxed">${escapeHtml(t.comment || '')}</td>
                </tr>`;
              }).join('')}
            </tbody>
          </table>
        </div>`
      : `<div class="px-4 py-6 text-center text-xs text-[#7f91a8]">当日无重点成交单据记录。</div>`;

    const signalCountText = isFiniteNum(m.signals_total)
      ? `信号 ${Number(m.signals_total)} (破位 ${Number(m.signals_breakout_15m || 0)} · 共振 ${Number(m.signals_five_tf || 0)})`
      : '';

    panel.innerHTML = `
      <div class="ledger-frame overflow-hidden">
        <div class="px-4 py-3 bg-[#121822] border-b border-[#222b38] flex flex-wrap items-center justify-between gap-3">
          <div class="space-y-1">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="text-base font-bold font-mono text-[#f1f5f9]">${escapeHtml(formatDateWithWeekday(current.review_date))}</h2>
              <span class="px-2 py-0.5 rounded-[3px] border text-xs font-mono font-bold ${gm.badgeCls}">${escapeHtml(gm.grade)} 级 · ${escapeHtml(String(current.total_score))} 分</span>
            </div>
            <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] font-mono tabular-nums text-[#9fb0c5]">
              <span>当日净盈亏 <strong class="${pnlCls}">${escapeHtml(pnlVal === null ? '--' : formatSignedUsd(pnlVal))}</strong></span>
              ${realizedVal !== null ? `<span>已实现 ${escapeHtml(formatSignedUsd(realizedVal))}</span>` : ''}
              ${feeVal !== null ? `<span>手续费 $${escapeHtml(feeVal.toFixed(2))}</span>` : ''}
              ${isFiniteNum(m.orders_count) && Number(m.orders_count) > 0 ? `<span>当日委托 ${Number(m.orders_count)} 笔</span>` : ''}
              ${isFiniteNum(m.trades_count) ? `<span>平仓结算 ${Number(m.trades_count)} 轮 (${Number(m.wins || 0)}胜/${Number(m.losses || 0)}负)</span>` : ''}
              ${signalCountText ? `<span>${escapeHtml(signalCountText)}</span>` : ''}
            </div>
          </div>
          <div class="text-right font-mono tabular-nums">
            <div class="text-2xl font-bold leading-none text-[#f1f5f9]">${escapeHtml(String(current.total_score))}<span class="text-xs font-normal text-[#7f91a8]"> / 100</span></div>
            <div class="text-[10px] text-[#7f91a8] mt-1">更新于 ${escapeHtml(String(current.updated_at || '').slice(0, 16).replace('T', ' '))}</div>
          </div>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 bg-[#222b38] gap-px border-b border-[#222b38]">
          ${scoreCardsHtml}
        </div>

        <div class="px-4 py-3 bg-[#0e131b] border-l-4" style="border-left-color: ${gm.accentHex};">
          <div class="text-[11px] font-mono uppercase tracking-wider text-[#7f91a8] mb-1">今日总评</div>
          <p class="text-[13px] leading-relaxed text-[#f1f5f9]">${escapeHtml(current.summary || '')}</p>
        </div>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
        <section class="ledger-frame overflow-hidden">
          <div class="px-3.5 py-2 bg-[#22c58b]/10 border-b border-[#22c58b]/25 flex items-center justify-between">
            <h3 class="text-xs font-semibold text-[#38d99f]">做得好的亮点</h3>
            <span class="text-[10px] font-mono text-[#38d99f]/80">${highlights.length} 项</span>
          </div>
          <ul class="p-3.5 space-y-2 text-xs text-[#cbd5e1] leading-relaxed">
            ${highlights.length > 0
              ? highlights.map((h) => `<li class="flex items-start gap-2"><span class="text-[#38d99f] font-mono mt-0.5">+</span><span>${escapeHtml(h)}</span></li>`).join('')
              : '<li class="text-[#7f91a8]">暂无亮点记录</li>'}
          </ul>
        </section>

        <section class="ledger-frame overflow-hidden">
          <div class="px-3.5 py-2 bg-[#f25565]/10 border-b border-[#f25565]/25 flex items-center justify-between">
            <h3 class="text-xs font-semibold text-[#f8717e]">主要失误与扣分项</h3>
            <span class="text-[10px] font-mono text-[#f8717e]/80">${mistakes.length} 项</span>
          </div>
          <ul class="p-3.5 space-y-2 text-xs text-[#cbd5e1] leading-relaxed">
            ${mistakes.length > 0
              ? mistakes.map((mk) => `<li class="flex items-start gap-2"><span class="text-[#f8717e] font-mono mt-0.5">!</span><span>${escapeHtml(mk)}</span></li>`).join('')
              : '<li class="text-[#7f91a8]">当日无明显纪律扣分项</li>'}
          </ul>
        </section>
      </div>

      <section class="ledger-frame overflow-hidden">
        <div class="px-4 py-2.5 bg-[#121822] border-b border-[#222b38] flex items-center justify-between gap-2">
          <h3 class="text-xs font-semibold text-[#f1f5f9]">重点单据逐笔复盘</h3>
          <span class="text-[11px] font-sans text-[#7f91a8]">点击标的可弹出 K 线与开单信号对比图</span>
        </div>
        ${tradesHtml}
      </section>

      <section class="ledger-frame overflow-hidden">
        <div class="px-4 py-2 bg-[#121822] border-b border-[#222b38]">
          <h3 class="text-xs font-semibold text-[#f5c451]">明日纪律执行清单</h3>
        </div>
        <ol class="p-3.5 space-y-2 text-xs text-[#f1f5f9] leading-relaxed">
          ${actionItems.length > 0
            ? actionItems.map((act, idx) => `<li class="flex items-start gap-2.5"><span class="px-1.5 py-0.5 rounded-[3px] bg-[#192231] border border-[#283446] font-mono text-[10px] text-[#f5c451] shrink-0">${idx + 1}</span><span>${escapeHtml(act)}</span></li>`).join('')
            : '<li class="text-[#7f91a8]">暂无附加行动项</li>'}
        </ol>
      </section>
    `;
  }

  function renderAll(stats) {
    renderOverview(stats);
    renderTrendChart();
    renderDateList();
    renderDetailPanel();
  }

  function applyPayload(data) {
    const payload = data && typeof data === 'object' ? data : {};
    allReviews = Array.isArray(payload.reviews) ? payload.reviews : [];
    scoreTrend = Array.isArray(payload.score_trend) ? payload.score_trend : [];
    if (!activeDate || !allReviews.some((r) => r.review_date === activeDate)) {
      activeDate = allReviews.length > 0 ? allReviews[0].review_date : null;
    }

    const badgeEl = global.document.getElementById('review-status-badge');
    const updatedEl = global.document.getElementById('review-updated-text');
    const statusEl = global.document.getElementById('review-load-status');
    const workspaceEl = global.document.getElementById('review-workspace');

    const count = allReviews.length;
    if (badgeEl) {
      badgeEl.innerHTML = count > 0
        ? `<span class="w-1.5 h-1.5 rounded-full bg-[#22c58b]" aria-hidden="true"></span><span>已归档 ${count} 篇</span>`
        : `<span class="w-1.5 h-1.5 rounded-full bg-[#f0b429]" aria-hidden="true"></span><span>暂无归档</span>`;
    }
    if (updatedEl) {
      updatedEl.textContent = payload.updated_at ? String(payload.updated_at).slice(0, 16).replace('T', ' ') : '--';
    }
    if (statusEl) statusEl.hidden = true;
    if (workspaceEl) workspaceEl.hidden = false;

    renderAll(payload.stats || { count });
  }

  async function fetchReviews() {
    const statusEl = global.document.getElementById('review-load-status');
    try {
      const [revRes, sigRes, drawRes] = await Promise.all([
        global.fetch('api/reviews?limit=60'),
        global.fetch('api/signals?hours=168&limit=600').catch(() => null),
        global.fetch('api/drawings').catch(() => null),
      ]);
      if (!revRes.ok) {
        throw new Error(`HTTP ${revRes.status}`);
      }
      const revData = await revRes.json();
      if (sigRes && sigRes.ok) {
        const sigData = await sigRes.json();
        signalsCache = Array.isArray(sigData.signals) ? sigData.signals : [];
      }
      if (drawRes && drawRes.ok) {
        const drawData = await drawRes.json();
        drawingsCache = (drawData && drawData.symbols) || {};
      }
      applyPayload(revData);
    } catch (err) {
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.textContent = `加载每日复盘失败: ${err && err.message ? err.message : String(err)}`;
      }
    }
  }

  function bindEvents() {
    const doc = global.document;
    if (!doc) return;

    const refreshBtn = doc.getElementById('btn-review-refresh');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => {
        fetchReviews();
      });
    }

    const filterAllBtn = doc.getElementById('btn-filter-all');
    const filterLowBtn = doc.getElementById('btn-filter-low');
    const syncFilterUi = () => {
      if (filterAllBtn) {
        filterAllBtn.setAttribute('aria-pressed', onlyLowScore ? 'false' : 'true');
        filterAllBtn.className = `review-filter-btn px-2 py-0.5 ${!onlyLowScore ? 'bg-[#192231] text-[#f1f5f9] font-semibold' : 'text-[#9fb0c5] hover:bg-[#151c27]'}`;
      }
      if (filterLowBtn) {
        filterLowBtn.setAttribute('aria-pressed', onlyLowScore ? 'true' : 'false');
        filterLowBtn.className = `review-filter-btn px-2 py-0.5 ${onlyLowScore ? 'bg-[#192231] text-[#f1f5f9] font-semibold' : 'text-[#9fb0c5] hover:bg-[#151c27]'}`;
      }
    };
    if (filterAllBtn) {
      filterAllBtn.addEventListener('click', () => {
        onlyLowScore = false;
        syncFilterUi();
        renderDateList();
        renderDetailPanel();
      });
    }
    if (filterLowBtn) {
      filterLowBtn.addEventListener('click', () => {
        onlyLowScore = true;
        syncFilterUi();
        renderDateList();
        renderDetailPanel();
      });
    }

    const listEl = doc.getElementById('review-date-list');
    if (listEl) {
      listEl.addEventListener('click', (e) => {
        const btn = e.target && typeof e.target.closest === 'function' ? e.target.closest('.review-date-btn') : null;
        if (!btn) return;
        const d = btn.getAttribute('data-review-date');
        if (d) {
          activeDate = d;
          renderDateList();
          renderDetailPanel();
        }
      });
    }

    const detailEl = doc.getElementById('review-detail-panel');
    if (detailEl) {
      detailEl.addEventListener('click', (e) => {
        const btn = e.target && typeof e.target.closest === 'function' ? e.target.closest('.btn-review-kline') : null;
        if (!btn || !global.SecondLegKlineModal) return;
        const sym = btn.getAttribute('data-sym');
        if (!sym) return;
        const symSignals = signalsCache.filter((s) => String(s.symbol).toUpperCase() === sym.toUpperCase());
        const symDrawings = drawingsCache[sym] || drawingsCache[sym.toUpperCase()] || null;
        global.SecondLegKlineModal.open(
          sym,
          Common.getTvSymbol(sym),
          null,
          { type: 'candidate', candidate: { symbol: sym }, drawings: symDrawings, signals: symSignals },
          { interval: '15m' }
        );
      });
    }
  }

  function init() {
    Common.ensureConfig().catch(() => {});
    bindEvents();
    fetchReviews();
  }

  if (global.document && typeof global.document.addEventListener === 'function') {
    global.document.addEventListener('DOMContentLoaded', init);
  }

  global.SecondLegReview = Object.freeze({
    applyPayload,
    gradeMeta,
    formatDateWithWeekday,
    setLowScoreFilter: (val) => {
      onlyLowScore = Boolean(val);
      renderDateList();
      renderDetailPanel();
    },
    selectDate: (d) => {
      activeDate = String(d || '');
      renderDateList();
      renderDetailPanel();
    },
  });
})(window);
