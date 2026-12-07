/* Pure SVG charts for myfinance — Classic Windows 95 VGA palette, zero external dependencies */
(function (global) {
  function safeNum(val) {
    const n = Number(val);
    return Number.isFinite(n) ? n : 0;
  }

  function safeColor(color) {
    const c = String(color || "").trim();
    return /^#[0-9a-fA-F]{3,8}$/.test(c) ? c : "#008080";
  }

  function fmtMoney(num, decimals) {
    const dec = Number.isInteger(decimals) ? decimals : 2;
    return safeNum(num).toLocaleString("en-US", {
      minimumFractionDigits: dec,
      maximumFractionDigits: dec,
    });
  }

  function fmtAxisTick(val) {
    const v = safeNum(val);
    const abs = Math.abs(v);
    if (abs >= 999_500_000) return `${(v / 1_000_000_000).toFixed(1)}B`;
    if (abs >= 999_500) return `${(v / 1_000_000).toFixed(1)}M`;
    if (abs >= 10_000) return `${Math.round(v / 1_000)}k`;
    if (abs >= 1_000) return `${(v / 1_000).toFixed(1)}k`;
    if (abs > 0 && abs < 10 && !Number.isInteger(v)) {
      return String(Number(v.toFixed(2)));
    }
    return String(Math.round(v));
  }

  function niceChartStep(span, decimals) {
    if (span <= 0) return decimals === 0 ? 1 : 0.25;
    const rawStep = span / 4;
    const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
    const norm = rawStep / mag;
    const mult = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10;
    const step = mult * mag;
    return decimals === 0 ? Math.max(1, Math.ceil(step)) : step;
  }

  function escHtml(str) {
    return String(str === null || str === undefined ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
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
    const rawMax = Math.max(0, ...trends.map((t) => Math.max(safeNum(t.income), safeNum(t.expense))));
    let niceMax;
    if (rawMax <= 0) {
      niceMax = curr.decimals === 0 ? 10000 : 100;
    } else {
      const step = niceChartStep(rawMax, curr.decimals);
      niceMax = Math.max(step * 4, Math.ceil(rawMax / step) * step);
    }
    const maxTickLen = Math.max(...[0, 1, 2, 3, 4].map((i) => fmtAxisTick((niceMax / 4) * i).length));
    const padL = maxTickLen > 6 ? 64 : 52;
    const padR = 14;
    const padT = 18;
    const padB = 34;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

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
    const labelStep = trends.length > 12 ? Math.ceil(trends.length / 12) : 1;
    let barsSvg = "";

    trends.forEach((t, idx) => {
      const cx = padL + idx * slotW + slotW / 2;
      const incVal = Math.max(0, safeNum(t.income));
      const expVal = Math.max(0, safeNum(t.expense));
      const incH = incVal > 0 ? Math.max(2, (incVal / niceMax) * plotH) : 0;
      const expH = expVal > 0 ? Math.max(2, (expVal / niceMax) * plotH) : 0;
      const incY = padT + plotH - incH;
      const expY = padT + plotH - expH;
      const monthLbl = String(t.label || "").split(" ")[0];
      const incRect = incVal > 0
        ? `<rect x="${(cx - barW - 2).toFixed(1)}" y="${incY.toFixed(1)}" width="${barW}" height="${incH.toFixed(1)}"
                rx="0" fill="#008000" stroke="#004000" stroke-width="1">
            <title>${escHtml(t.label)} Income: ${fmtMoney(incVal, curr.decimals)} ${escHtml(curr.code)}</title>
          </rect>`
        : "";
      const expRect = expVal > 0
        ? `<rect x="${(cx + 2).toFixed(1)}" y="${expY.toFixed(1)}" width="${barW}" height="${expH.toFixed(1)}"
                rx="0" fill="#C00000" stroke="#600000" stroke-width="1">
            <title>${escHtml(t.label)} Expenses: ${fmtMoney(expVal, curr.decimals)} ${escHtml(curr.code)}</title>
          </rect>`
        : "";
      const xLabel = idx % labelStep === 0
        ? `<text x="${cx.toFixed(1)}" y="${height - 10}" text-anchor="middle"
                fill="#000000" font-size="10">${escHtml(monthLbl)}</text>`
        : "";

      barsSvg += `
        <g>
          ${incRect}
          ${expRect}
          ${xLabel}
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
    const positive = breakdown.filter((item) => safeNum(item.spent) > 0);
    const total = positive.reduce((acc, item) => acc + safeNum(item.spent), 0);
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

    positive.forEach((item) => {
      const val = safeNum(item.spent);
      const frac = val / total;
      const dash = frac * circ;
      const col = safeColor(item.color);
      arcs += `
        <circle cx="${cx}" cy="${cy}" r="${r}" fill="none"
                stroke="${col}" stroke-width="${strokeW}"
                stroke-dasharray="${dash.toFixed(2)} ${(circ - dash).toFixed(2)}"
                stroke-dashoffset="${(-offset).toFixed(2)}"
                transform="rotate(-90 ${cx} ${cy})">
          <title>${escHtml(item.name)}: ${fmtMoney(val, curr.decimals)} ${escHtml(curr.code)} (${(frac * 100).toFixed(1)}%)</title>
        </circle>
      `;
      offset += dash;
    });

    const legendRows = positive
      .map((item) => {
        const val = safeNum(item.spent);
        const pct = ((val / total) * 100).toFixed(1);
        const col = safeColor(item.color);
        return `
          <div class="legend-row">
            <span class="legend-label"><span class="legend-dot" style="background:${col}"></span>${escHtml(item.icon)} ${escHtml(item.name)}</span>
            <span class="num"><strong>${fmtMoney(val, curr.decimals)}</strong> <span class="muted">(${pct}%)</span></span>
          </div>
        `;
      })
      .join("");

    const rawTotalText = fmtMoney(total, curr.decimals);
    const totalText = rawTotalText.length > 15 ? fmtAxisTick(total) : rawTotalText;
    const totalFontSize = totalText.length > 10
      ? Math.max(7.5, Number((125 / totalText.length).toFixed(1)))
      : 12.5;

    container.innerHTML = `
      <div class="donut-wrap">
        <svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" style="width:${size}px;max-width:100%;flex-shrink:0" role="img" aria-label="Spending breakdown donut chart">
          <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="#DFDFDF" stroke-width="${strokeW}" />
          ${arcs}
          <circle cx="${cx}" cy="${cy}" r="${r - strokeW / 2}" fill="#FFFFFF" stroke="#808080" stroke-width="1" />
          <text x="${cx}" y="${cy - 3}" text-anchor="middle" fill="#000000" font-family="Courier New, monospace" font-size="${totalFontSize}" font-weight="700">
            <title>${escHtml(rawTotalText)} ${escHtml(curr.code)}</title>${escHtml(totalText)}
          </text>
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

    const hasActivity = trends.some(
      (t) => safeNum(t.income) !== 0 || safeNum(t.expense) !== 0 || safeNum(t.net) !== 0
    );
    if (!hasActivity) {
      container.innerHTML = '<p class="muted sm">No cashflow activity recorded yet.</p>';
      return;
    }

    const curr = normCurrency(currency);
    const width = 520;
    const height = 220;
    const vals = trends.map((t) => safeNum(t.net));
    const rawMin = Math.min(0, ...vals);
    const rawMax = Math.max(0, ...vals);
    const maxAbs = Math.max(rawMax, Math.abs(rawMin));
    const step = niceChartStep(maxAbs, curr.decimals);
    let minVal = rawMin < 0 ? -Math.ceil(Math.abs(rawMin) / step) * step : 0;
    let maxVal = rawMax > 0 ? Math.ceil(rawMax / step) * step : 0;
    if (maxVal === 0 && minVal === 0) {
      maxVal = curr.decimals === 0 ? 100 : 10;
    }
    const span = Math.max(1e-6, maxVal - minVal);
    const maxTickLen = Math.max(fmtAxisTick(maxVal).length, fmtAxisTick(minVal).length);
    const padL = maxTickLen > 6 ? 64 : 54;
    const padR = 16;
    const padT = 18;
    const padB = 34;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

    const toX = (i) => padL + (trends.length === 1 ? plotW / 2 : (i / (trends.length - 1)) * plotW);
    const toY = (v) => padT + plotH - ((v - minVal) / span) * plotH;

    const zeroY = toY(0);
    const points = trends.map((t, i) => [toX(i), toY(safeNum(t.net)), t]);
    const pathD = points.map((p, i) => `${i === 0 ? "M" : "L"} ${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
    const areaD = `${pathD} L ${points[points.length - 1][0].toFixed(1)} ${zeroY.toFixed(1)} L ${points[0][0].toFixed(1)} ${zeroY.toFixed(1)} Z`;

    const labelStep = trends.length > 12 ? Math.ceil(trends.length / 12) : 1;
    const dots = points
      .map(
        ([x, y, t], idx) => {
          const netVal = safeNum(t.net);
          const xLabel = idx % labelStep === 0
            ? `<text x="${x.toFixed(1)}" y="${height - 10}" text-anchor="middle" fill="#000000" font-size="10">${escHtml(String(t.label || "").split(" ")[0])}</text>`
            : "";
          return `
        <rect x="${(x - 3.5).toFixed(1)}" y="${(y - 3.5).toFixed(1)}" width="7" height="7"
              fill="${netVal >= 0 ? "#008000" : "#C00000"}" stroke="#FFFFFF" stroke-width="1.5">
          <title>${escHtml(t.label)} Net: ${fmtMoney(netVal, curr.decimals)} ${escHtml(curr.code)}</title>
        </rect>
        ${xLabel}
      `;
        }
      )
      .join("");

    const zeroTextY = zeroY + 4;
    const maxTextY = padT + 8;
    const minTextY = padT + plotH + 3;
    const maxLabel = Math.abs(maxTextY - zeroTextY) >= 12
      ? `<text x="${padL - 8}" y="${maxTextY.toFixed(1)}" text-anchor="end" fill="#000000" font-family="Courier New, monospace" font-size="10">${escHtml(fmtAxisTick(maxVal))}</text>`
      : "";
    const minLabel = minVal < 0 && Math.abs(minTextY - zeroTextY) >= 12
      ? `<text x="${padL - 8}" y="${minTextY.toFixed(1)}" text-anchor="end" fill="#C00000" font-family="Courier New, monospace" font-size="10">${escHtml(fmtAxisTick(minVal))}</text>`
      : "";

    container.innerHTML = `
      <svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Net savings trend chart">
        <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" stroke="#000000" stroke-width="1" />
        <line x1="${padL}" y1="${zeroY.toFixed(1)}" x2="${width - padR}" y2="${zeroY.toFixed(1)}" stroke="#808080" stroke-dasharray="2,2" />
        <text x="${padL - 8}" y="${zeroTextY.toFixed(1)}" text-anchor="end" fill="#000000" font-family="Courier New, monospace" font-size="10">0</text>
        ${maxLabel}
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
