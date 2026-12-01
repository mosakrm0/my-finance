/* Pure SVG charts for myfinance — Classic Windows 95 VGA palette, zero external dependencies */
(function (global) {
  function fmtMoney(num, decimals) {
    const dec = Number.isInteger(decimals) ? decimals : 2;
    return Number(num || 0).toLocaleString("en-US", {
      minimumFractionDigits: dec,
      maximumFractionDigits: dec,
    });
  }

  function fmtAxisTick(val) {
    const abs = Math.abs(val);
    if (abs >= 1_000_000) return `${(val / 1_000_000).toFixed(1)}M`;
    if (abs >= 10_000) return `${Math.round(val / 1_000)}k`;
    if (abs >= 1_000) return `${(val / 1_000).toFixed(1)}k`;
    return String(Math.round(val));
  }

  function escHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function normCurrency(currency) {
    const c = currency || {};
    return {
      code: c.code || "USD",
      decimals: Number.isInteger(c.decimals) ? c.decimals : 2,
    };
  }

  function renderIncomeExpenseChart(container, trends, currency) {
    if (!container) return;
    if (!trends || trends.length === 0) {
      container.innerHTML = '<p class="muted sm">No monthly cashflow data yet.</p>';
      return;
    }

    const curr = normCurrency(currency);
    const width = 520;
    const height = 220;
    const padL = 52;
    const padR = 14;
    const padT = 18;
    const padB = 34;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

    const maxVal = Math.max(
      curr.decimals === 0 ? 10000 : 100,
      ...trends.map((t) => Math.max(t.income || 0, t.expense || 0))
    );
    const stepBase = curr.decimals === 0 ? 5000 : 50;
    const niceMax = Math.ceil(maxVal / stepBase) * stepBase;

    let gridSvg = "";
    for (let i = 0; i <= 4; i++) {
      const val = (niceMax / 4) * i;
      const y = padT + plotH - (val / niceMax) * plotH;
      gridSvg += `
        <line x1="${padL}" y1="${y.toFixed(1)}" x2="${width - padR}" y2="${y.toFixed(1)}"
              stroke="#808080" stroke-opacity="0.45" stroke-dasharray="2,2" />
        <text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end"
              fill="#000000" font-family="Courier New, monospace" font-size="10">${escHtml(fmtAxisTick(val))}</text>
      `;
    }

    const slotW = plotW / trends.length;
    const barW = Math.min(20, slotW * 0.28);
    let barsSvg = "";

    trends.forEach((t, idx) => {
      const cx = padL + idx * slotW + slotW / 2;
      const incVal = t.income || 0;
      const expVal = t.expense || 0;
      const incH = (incVal / niceMax) * plotH;
      const expH = (expVal / niceMax) * plotH;
      const incY = padT + plotH - incH;
      const expY = padT + plotH - expH;

      barsSvg += `
        <g>
          <rect x="${(cx - barW - 2).toFixed(1)}" y="${incY.toFixed(1)}" width="${barW}" height="${Math.max(2, incH).toFixed(1)}"
                rx="0" fill="#008000" stroke="#004000" stroke-width="1">
            <title>${escHtml(t.label)} Income: ${fmtMoney(incVal, curr.decimals)} ${escHtml(curr.code)}</title>
          </rect>
          <rect x="${(cx + 2).toFixed(1)}" y="${expY.toFixed(1)}" width="${barW}" height="${Math.max(2, expH).toFixed(1)}"
                rx="0" fill="#C00000" stroke="#600000" stroke-width="1">
            <title>${escHtml(t.label)} Expenses: ${fmtMoney(expVal, curr.decimals)} ${escHtml(curr.code)}</title>
          </rect>
          <text x="${cx.toFixed(1)}" y="${height - 10}" text-anchor="middle"
                fill="#000000" font-size="10">${escHtml(t.label.split(" ")[0])}</text>
        </g>
      `;
    });

    container.innerHTML = `
      <div style="width:100%">
        <svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Income vs Expenses chart">
          <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" stroke="#000000" stroke-width="1" />
          <line x1="${padL}" y1="${padT + plotH}" x2="${width - padR}" y2="${padT + plotH}" stroke="#000000" stroke-width="1" />
          ${gridSvg}
          ${barsSvg}
        </svg>
        <div class="row-gap sm" style="justify-content:center; margin-top:4px;">
          <span><span class="legend-dot" style="background:#008000"></span>Income</span>
          <span><span class="legend-dot" style="background:#C00000"></span>Expenses</span>
        </div>
      </div>
    `;
  }

  function renderSpendingDonut(container, breakdown, currency) {
    if (!container) return;
    if (!breakdown || breakdown.length === 0) {
      container.innerHTML = '<p class="muted sm">No expenses logged for this month yet.</p>';
      return;
    }

    const curr = normCurrency(currency);
    const total = breakdown.reduce((acc, item) => acc + (item.spent || 0), 0);
    if (total <= 0) {
      container.innerHTML = '<p class="muted sm">No expenses logged for this month yet.</p>';
      return;
    }

    const size = 176;
    const cx = size / 2;
    const cy = size / 2;
    const r = 62;
    const strokeW = 24;
    const circ = 2 * Math.PI * r;
    let offset = 0;
    let arcs = "";

    breakdown.forEach((item) => {
      const val = item.spent || 0;
      const frac = val / total;
      const dash = frac * circ;
      arcs += `
        <circle cx="${cx}" cy="${cy}" r="${r}" fill="none"
                stroke="${escHtml(item.color || "#008080")}" stroke-width="${strokeW}"
                stroke-dasharray="${dash.toFixed(2)} ${(circ - dash).toFixed(2)}"
                stroke-dashoffset="${(-offset).toFixed(2)}"
                transform="rotate(-90 ${cx} ${cy})">
          <title>${escHtml(item.name)}: ${fmtMoney(val, curr.decimals)} ${escHtml(curr.code)} (${(frac * 100).toFixed(1)}%)</title>
        </circle>
      `;
      offset += dash;
    });

    const legendRows = breakdown
      .map((item) => {
        const val = item.spent || 0;
        const pct = ((val / total) * 100).toFixed(1);
        return `
          <div class="legend-row">
            <span class="legend-label"><span class="legend-dot" style="background:${escHtml(item.color)}"></span>${escHtml(item.icon)} ${escHtml(item.name)}</span>
            <span class="num"><strong>${fmtMoney(val, curr.decimals)}</strong> <span class="muted">(${pct}%)</span></span>
          </div>
        `;
      })
      .join("");

    container.innerHTML = `
      <div class="donut-wrap">
        <svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" style="width:${size}px;max-width:100%;flex-shrink:0" role="img" aria-label="Spending breakdown donut chart">
          <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="#DFDFDF" stroke-width="${strokeW}" />
          ${arcs}
          <circle cx="${cx}" cy="${cy}" r="${r - strokeW / 2}" fill="#FFFFFF" stroke="#808080" stroke-width="1" />
          <text x="${cx}" y="${cy - 3}" text-anchor="middle" fill="#000000" font-family="Courier New, monospace" font-size="12.5" font-weight="700">${escHtml(fmtMoney(total, curr.decimals))}</text>
          <text x="${cx}" y="${cy + 13}" text-anchor="middle" fill="#4A4A4A" font-size="9" font-weight="700">${escHtml(curr.code)} SPENT</text>
        </svg>
        <div class="donut-legend">${legendRows}</div>
      </div>
    `;
  }

  function renderNetTrendChart(container, trends, currency) {
    if (!container) return;
    if (!trends || trends.length === 0) {
      container.innerHTML = '<p class="muted sm">No trend data yet.</p>';
      return;
    }

    const curr = normCurrency(currency);
    const width = 520;
    const height = 220;
    const padL = 54;
    const padR = 16;
    const padT = 18;
    const padB = 34;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

    const vals = trends.map((t) => t.net || 0);
    const minVal = Math.min(0, ...vals);
    const maxVal = Math.max(curr.decimals === 0 ? 10000 : 100, ...vals);
    const span = Math.max(1, maxVal - minVal);

    const toX = (i) => padL + (trends.length === 1 ? plotW / 2 : (i / (trends.length - 1)) * plotW);
    const toY = (v) => padT + plotH - ((v - minVal) / span) * plotH;

    const zeroY = toY(0);
    const points = trends.map((t, i) => [toX(i), toY(t.net || 0), t]);
    const pathD = points.map((p, i) => `${i === 0 ? "M" : "L"} ${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
    const areaD = `${pathD} L ${points[points.length - 1][0].toFixed(1)} ${zeroY.toFixed(1)} L ${points[0][0].toFixed(1)} ${zeroY.toFixed(1)} Z`;

    const dots = points
      .map(
        ([x, y, t]) => `
        <rect x="${(x - 3.5).toFixed(1)}" y="${(y - 3.5).toFixed(1)}" width="7" height="7"
              fill="${(t.net || 0) >= 0 ? "#008000" : "#C00000"}" stroke="#FFFFFF" stroke-width="1.5">
          <title>${escHtml(t.label)} Net: ${fmtMoney(t.net || 0, curr.decimals)} ${escHtml(curr.code)}</title>
        </rect>
        <text x="${x.toFixed(1)}" y="${height - 10}" text-anchor="middle" fill="#000000" font-size="10">${escHtml(t.label.split(" ")[0])}</text>
      `
      )
      .join("");

    const minLabel = minVal < 0
      ? `<text x="${padL - 8}" y="${(padT + plotH + 3).toFixed(1)}" text-anchor="end" fill="#C00000" font-family="Courier New, monospace" font-size="10">${escHtml(fmtAxisTick(minVal))}</text>`
      : "";

    container.innerHTML = `
      <svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Net savings trend chart">
        <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" stroke="#000000" stroke-width="1" />
        <line x1="${padL}" y1="${zeroY.toFixed(1)}" x2="${width - padR}" y2="${zeroY.toFixed(1)}" stroke="#808080" stroke-dasharray="2,2" />
        <text x="${padL - 8}" y="${(zeroY + 4).toFixed(1)}" text-anchor="end" fill="#000000" font-family="Courier New, monospace" font-size="10">0</text>
        <text x="${padL - 8}" y="${(padT + 8).toFixed(1)}" text-anchor="end" fill="#000000" font-family="Courier New, monospace" font-size="10">${escHtml(fmtAxisTick(maxVal))}</text>
        ${minLabel}
        <path d="${areaD}" fill="#008080" fill-opacity="0.16" />
        <path d="${pathD}" fill="none" stroke="#000080" stroke-width="2" />
        ${dots}
      </svg>
    `;
  }

  global.FinanceCharts = {
    renderIncomeExpenseChart,
    renderSpendingDonut,
    renderNetTrendChart,
  };
})(window);
