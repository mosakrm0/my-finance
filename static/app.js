/* myfinance — Personal Finance SPA Controller */
(function () {
  const state = {
    month: currentMonthStr(),
    activeTab: "overview",
    currency: { code: "USD", symbol: "$", decimals: 2, name: "US Dollar" },
    currencies: [],
    dashboard: null,
    categories: [],
    accounts: [],
    transactions: [],
    budgets: null,
    goals: [],
    debts: [],
    recurring: [],
    rules: [],
    analysis: null,
    settings: null,
    auth: { authenticated: false, needs_setup: false, allow_registration: true },
  };

  let txRequestSeq = 0;
  let overviewRequestSeq = 0;
  let budgetsRequestSeq = 0;
  let goalsRequestSeq = 0;
  let analysisRequestSeq = 0;
  let settingsRequestSeq = 0;
  let usersRequestSeq = 0;
  let confirmResolver = null;
  let lastFocusedEl = null;
  let authMode = "signin"; // "signin" | "signup" | "setup"
  let budgetsDirty = false;
  let budgetScopePromptActive = false;

  function currentMonthStr() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
  }

  function todayDateStr() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  function shiftMonth(ym, delta) {
    const [y, m] = ym.split("-").map(Number);
    const total = y * 12 + (m - 1) + delta;
    const ny = Math.floor(total / 12);
    const nm = (total % 12) + 1;
    return `${String(ny).padStart(4, "0")}-${String(nm).padStart(2, "0")}`;
  }

  function formatMonthLabel(ym) {
    const [y, m] = ym.split("-").map(Number);
    const d = new Date(y, m - 1, 1);
    return d.toLocaleDateString("en-US", { month: "short", year: "numeric" });
  }

  function currencyStep(decimals) {
    const dec = Number.isInteger(decimals) ? decimals : state.currency.decimals;
    if (dec === 0) return "1";
    if (dec === 3) return "0.001";
    return "0.01";
  }

  function currencyPlaceholder(decimals) {
    const dec = Number.isInteger(decimals) ? decimals : state.currency.decimals;
    if (dec === 0) return "0";
    if (dec === 3) return "0.000";
    return "0.00";
  }

  function fmtUnits(units) {
    const raw = Number(units || 0) / 1000;
    const threshold = Math.pow(10, -state.currency.decimals) / 2;
    const num = Math.abs(raw) < threshold ? 0 : raw;
    return num.toLocaleString("en-US", {
      minimumFractionDigits: state.currency.decimals,
      maximumFractionDigits: state.currency.decimals,
    });
  }

  function fmtFixed(num) {
    return Number(num || 0).toFixed(state.currency.decimals);
  }

  function findCurrencyInfo(code) {
    const upper = String(code || "USD").toUpperCase();
    return (
      state.currencies.find((c) => c.code === upper) || {
        code: upper,
        symbol: upper,
        decimals: upper === "JPY" || upper === "KRW" ? 0 : ["JOD", "KWD", "BHD", "OMR"].includes(upper) ? 3 : 2,
        name: upper,
      }
    );
  }

  function applyCurrency(info) {
    if (!info) return;
    const resolved = typeof info === "string" ? findCurrencyInfo(info) : info;
    state.currency = {
      code: resolved.code || "USD",
      symbol: resolved.symbol || resolved.code || "USD",
      decimals: Number.isInteger(resolved.decimals) ? resolved.decimals : 2,
      name: resolved.name || resolved.code || "USD",
    };
    const c = state.currency.code;
    const tbCur = document.getElementById("titlebar-currency");
    const sbCur = document.getElementById("sidebar-currency");
    const trCur = document.getElementById("tray-currency");
    const incCur = document.getElementById("setting-income-currency");
    const incInp = document.getElementById("setting-planned-income");
    if (tbCur) tbCur.textContent = c;
    if (sbCur) sbCur.textContent = c;
    if (trCur) trCur.textContent = c;
    if (incCur) incCur.textContent = c;
    if (incInp) incInp.step = currencyStep();
    document.querySelectorAll(".js-currency-code").forEach((el) => {
      el.textContent = c;
    });
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeColor(color) {
    const c = String(color || "").trim();
    return /^#[0-9a-fA-F]{3,8}$/.test(c) ? c : "#008080";
  }

  function toast(msg, isError = false) {
    const box = document.getElementById("toast-container");
    const el = document.createElement("div");
    el.className = `toast${isError ? " error" : ""}`;
    el.setAttribute("role", isError ? "alert" : "status");
    const textEl = document.createElement("span");
    textEl.textContent = msg;
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-close";
    closeBtn.setAttribute("aria-label", "Dismiss notification");
    closeBtn.innerHTML = '<span aria-hidden="true">✕</span>';
    const timer = setTimeout(() => el.remove(), 3400);
    closeBtn.addEventListener("click", () => {
      clearTimeout(timer);
      el.remove();
    });
    el.appendChild(textEl);
    el.appendChild(closeBtn);
    box.appendChild(el);
  }

  async function runSafe(fn) {
    try {
      return await fn();
    } catch (err) {
      toast(err.message || "Operation failed", true);
      return null;
    }
  }

  async function withSubmitting(el, fn) {
    const btn = el && el.tagName === "FORM" ? el.querySelector('button[type="submit"]') : el;
    if (btn) btn.disabled = true;
    try {
      return await fn();
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function api(path, opts = {}) {
    const { headers: customHeaders, ...restOpts } = opts;
    const res = await fetch(path, {
      credentials: "same-origin",
      ...restOpts,
      headers: {
        ...(restOpts.body ? { "Content-Type": "application/json" } : {}),
        ...(customHeaders || {}),
      },
    });
    const ctype = res.headers.get("Content-Type") || "";
    const data = ctype.includes("application/json") ? await res.json() : await res.text();
    if (res.status === 401) {
      if (!path.startsWith("/api/auth/")) {
        clearPrivateState();
        showLoginOverlay(true);
      }
      throw new Error((data && data.error) || "Authentication required");
    }
    if (!res.ok) {
      throw new Error((data && data.error) || `Request failed (${res.status})`);
    }
    return data;
  }

  async function downloadExport(path, fallbackFilename) {
    const res = await fetch(path, { credentials: "same-origin" });
    if (res.status === 401) {
      const data = await res.json().catch(() => null);
      clearPrivateState();
      showLoginOverlay(true);
      throw new Error((data && data.error) || "Authentication required");
    }
    if (!res.ok) {
      const ctype = res.headers.get("Content-Type") || "";
      const data = ctype.includes("application/json")
        ? await res.json().catch(() => null)
        : await res.text().catch(() => "");
      throw new Error((data && data.error) || (typeof data === "string" && data) || `Export failed (${res.status})`);
    }
    const blob = await res.blob();
    let filename = fallbackFilename;
    const disp = res.headers.get("Content-Disposition") || "";
    const match = disp.match(/filename="?([^";]+)"?/i);
    if (match && match[1]) filename = match[1];
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function syncActiveTabDom(tab) {
    document.querySelectorAll(".nav-item, .taskbar-item").forEach((btn) => {
      const isActive = btn.dataset.tab === tab;
      btn.classList.toggle("active", isActive);
      if (isActive) {
        btn.setAttribute("aria-current", "page");
      } else {
        btn.removeAttribute("aria-current");
      }
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tab}`);
    });
  }

  function clearPrivateState() {
    txRequestSeq++;
    overviewRequestSeq++;
    budgetsRequestSeq++;
    goalsRequestSeq++;
    analysisRequestSeq++;
    settingsRequestSeq++;
    usersRequestSeq++;
    budgetsDirty = false;
    state.month = currentMonthStr();
    state.activeTab = "overview";
    state.dashboard = null;
    state.categories = [];
    state.accounts = [];
    state.transactions = [];
    state.budgets = null;
    state.goals = [];
    state.debts = [];
    state.recurring = [];
    state.rules = [];
    state.analysis = null;
    state.settings = null;
    state.auth = {
      authenticated: false,
      needs_setup: false,
      allow_registration: state.auth ? state.auth.allow_registration !== false : true,
    };
    applyCurrency({ code: "USD", symbol: "$", decimals: 2, name: "US Dollar" });
    syncActiveTabDom("overview");
    updateMonthUi();
    updateAuthChrome(state.auth);

    const ids = [
      "overview-alerts",
      "overview-kpis",
      "featured-goal-card",
      "chart-income-expense",
      "chart-spending-donut",
      "overview-budget-bars",
      "chart-net-trend",
      "overview-recent-tx",
      "tx-accounts-strip",
      "tx-summary-bar",
      "transactions-list-wrap",
      "budget-rationale-banner",
      "budget-summary-kpis",
      "budget-categories-list",
      "goals-grid",
      "debts-list",
      "analysis-content",
      "recurring-list",
      "rules-list",
      "settings-accounts-list",
      "settings-categories-list",
      "settings-users-list",
    ];
    ids.forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.innerHTML = "";
    });
    const feat = document.getElementById("featured-goal-card");
    if (feat) feat.classList.add("hidden");

    const filterScope = document.getElementById("filter-month-scope");
    if (filterScope) filterScope.value = "current";
    ["filter-type", "filter-search", "rule-keyword", "setting-display-name", "setting-planned-income", "setting-current-password", "setting-new-password", "setting-confirm-password"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.value = "";
    });
    const filterCat = document.getElementById("filter-category");
    if (filterCat) {
      filterCat.innerHTML = '<option value="">All Categories</option>';
      filterCat.value = "";
    }
    const filterAcc = document.getElementById("filter-account");
    if (filterAcc) {
      filterAcc.innerHTML = '<option value="">All Accounts</option>';
      filterAcc.value = "";
    }
    const ruleCat = document.getElementById("rule-category");
    if (ruleCat) ruleCat.innerHTML = "";
    const settingCur = document.getElementById("setting-currency");
    if (settingCur) settingCur.innerHTML = "";
    const autoPost = document.getElementById("setting-auto-post");
    if (autoPost) autoPost.checked = false;
    const monthScopeRadio = document.querySelector('input[name="budget-scope"][value="month"]');
    if (monthScopeRadio) monthScopeRadio.checked = true;
  }

  /* Taskbar Clock & Start Menu */
  function updateTrayClock() {
    const el = document.getElementById("tray-clock");
    if (!el) return;
    const now = new Date();
    el.textContent = now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function getStartMenuItems() {
    const menu = document.getElementById("start-menu");
    if (!menu) return [];
    return Array.from(menu.querySelectorAll('[role="menuitem"]:not([disabled])')).filter(
      (el) => !el.classList.contains("hidden") && !el.closest(".hidden")
    );
  }

  function setStartMenuOpen(open, restoreFocus = false) {
    const menu = document.getElementById("start-menu");
    const btn = document.getElementById("start-btn");
    if (!menu || !btn) return;
    const wasOpen = !menu.classList.contains("hidden");
    menu.classList.toggle("hidden", !open);
    menu.setAttribute("aria-hidden", String(!open));
    btn.classList.toggle("open", open);
    btn.setAttribute("aria-expanded", String(open));
    if (open) {
      const items = getStartMenuItems();
      if (items.length) {
        setTimeout(() => items[0].focus(), 0);
      }
    } else if (wasOpen && restoreFocus) {
      btn.focus();
    }
  }

  function updateMonthUi() {
    document.getElementById("current-month-label").textContent = formatMonthLabel(state.month);
    const todayBtn = document.getElementById("today-month-btn");
    if (todayBtn) {
      todayBtn.classList.toggle("hidden", state.month === currentMonthStr());
    }
  }

  /* Auth & Setup */
  function setAuthMode(mode) {
    authMode = mode;
    const titlebar = document.getElementById("login-titlebar-text");
    const subtitle = document.getElementById("login-subtitle");
    const setupBanner = document.getElementById("auth-setup-banner");
    const modeTabs = document.getElementById("auth-mode-tabs");
    const modeSigninBtn = document.getElementById("mode-signin-btn");
    const modeSignupBtn = document.getElementById("mode-signup-btn");
    const confirmWrap = document.getElementById("login-password-confirm-wrap");
    const confirmInp = document.getElementById("login-password-confirm");
    const onboardingFields = document.getElementById("signup-onboarding-fields");
    const submitBtn = document.getElementById("login-submit-btn");
    const userInp = document.getElementById("login-username");
    const pwInp = document.getElementById("login-password");

    const isRegister = mode === "signup" || mode === "setup";
    const overlay = document.getElementById("login-overlay");
    onboardingFields.classList.toggle("hidden", !isRegister);
    onboardingFields.querySelectorAll("input, select, textarea, button").forEach((el) => {
      el.disabled = !isRegister;
    });
    confirmWrap.classList.toggle("hidden", !isRegister);
    confirmInp.required = isRegister;
    confirmInp.disabled = !isRegister;
    if (!isRegister) confirmInp.value = "";

    setupBanner.classList.toggle("hidden", mode !== "setup");
    modeTabs.classList.toggle("hidden", mode === "setup" || !state.auth.allow_registration);

    if (mode === "setup") {
      if (overlay) overlay.setAttribute("aria-label", "Initial administrator setup — myfinance");
      titlebar.textContent = "Initial Admin Setup — myfinance";
      subtitle.textContent = "Create your administrator account to get started.";
      submitBtn.textContent = "Complete Setup & Launch";
      pwInp.autocomplete = "new-password";
      pwInp.minLength = 8;
      pwInp.placeholder = "Min 8 characters";
      if (!userInp.value.trim()) userInp.value = "admin";
    } else if (mode === "signup") {
      if (overlay) overlay.setAttribute("aria-label", "Create a new account — myfinance");
      titlebar.textContent = "Create Account — myfinance";
      subtitle.textContent = "Register a private, isolated personal ledger.";
      modeSigninBtn.className = "btn btn-ghost btn-sm";
      modeSignupBtn.className = "btn btn-primary btn-sm";
      submitBtn.textContent = "Create Account & Start";
      pwInp.autocomplete = "new-password";
      pwInp.minLength = 8;
      pwInp.placeholder = "Min 8 characters";
    } else {
      if (overlay) overlay.setAttribute("aria-label", "Sign in to myfinance");
      titlebar.textContent = "Enter Network Password — myfinance";
      subtitle.textContent = "Sign in to access your personal finance ledger.";
      modeSigninBtn.className = "btn btn-primary btn-sm";
      modeSignupBtn.className = "btn btn-ghost btn-sm";
      submitBtn.textContent = "Sign In";
      pwInp.autocomplete = "current-password";
      pwInp.removeAttribute("minlength");
      pwInp.placeholder = "Enter password";
    }
    document.getElementById("login-error").classList.add("hidden");
  }

  function populateOnboardingCurrencies(defaultCode) {
    const sel = document.getElementById("reg-currency");
    if (!sel || !state.currencies.length) return;
    const target = defaultCode || state.currency.code || "USD";
    sel.innerHTML = state.currencies
      .map((c) => `<option value="${esc(c.code)}" ${c.code === target ? "selected" : ""}>${esc(c.code)} — ${esc(c.name)} (${esc(c.symbol)})</option>`)
      .join("");
    syncOnboardingCurrencyHints(sel.value);
  }

  function syncOnboardingCurrencyHints(code) {
    const info = findCurrencyInfo(code);
    const hint = document.getElementById("reg-currency-hint");
    if (hint) hint.textContent = info.code;
    const step = currencyStep(info.decimals);
    const ph = currencyPlaceholder(info.decimals);
    ["reg-bank", "reg-cash", "reg-income"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) {
        el.step = step;
        el.placeholder = ph;
      }
    });
    document.querySelectorAll(".reg-bill-row .bill-amount").forEach((el) => {
      el.step = step;
      el.placeholder = info.code;
    });
  }

  function syncBackgroundInert() {
    const backdrop = document.getElementById("modal-backdrop");
    const loginOverlay = document.getElementById("login-overlay");
    const modalOpen = Boolean(backdrop && !backdrop.classList.contains("hidden"));
    const loginOpen = Boolean(loginOverlay && !loginOverlay.classList.contains("hidden"));
    const shouldInert = modalOpen || loginOpen;
    const stage = document.querySelector(".desktop-stage");
    const taskbar = document.querySelector(".win-taskbar");
    [stage, taskbar].forEach((el) => {
      if (!el) return;
      el.inert = shouldInert;
      if (shouldInert) el.setAttribute("inert", "");
      else el.removeAttribute("inert");
    });
  }

  function getFocusableElements(container) {
    if (!container) return [];
    return Array.from(
      container.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => !el.closest(".hidden") && el.getClientRects().length > 0);
  }

  function handleDialogFocusTrap(container, e) {
    if (e.key !== "Tab") return;
    const focusables = getFocusableElements(container);
    if (!focusables.length) {
      e.preventDefault();
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey) {
      if (document.activeElement === first || !container.contains(document.activeElement)) {
        e.preventDefault();
        last.focus();
      }
    } else if (document.activeElement === last || !container.contains(document.activeElement)) {
      e.preventDefault();
      first.focus();
    }
  }

  function showLoginOverlay(show, forcedMode = null) {
    const el = document.getElementById("login-overlay");
    if (show) {
      closeModal();
      setStartMenuOpen(false);
      if (forcedMode) {
        setAuthMode(forcedMode);
      } else if (state.auth && state.auth.needs_setup) {
        setAuthMode("setup");
      } else {
        setAuthMode("signin");
      }
      el.classList.remove("hidden");
      el.setAttribute("aria-hidden", "false");
      syncBackgroundInert();
      setTimeout(() => {
        const uInp = document.getElementById("login-username");
        const pInp = document.getElementById("login-password");
        if (uInp && !uInp.value.trim()) uInp.focus();
        else if (pInp) pInp.focus();
      }, 50);
    } else {
      el.classList.add("hidden");
      el.setAttribute("aria-hidden", "true");
      syncBackgroundInert();
    }
  }

  function updateAuthChrome(status = state.auth) {
    const logoutBtn = document.getElementById("logout-btn");
    const startLockBtn = document.getElementById("start-lock-btn");
    const trayLock = document.getElementById("tray-lock-indicator");
    const sidebarUser = document.getElementById("sidebar-username");
    const settingsUser = document.getElementById("settings-current-user");
    const addUserBtn = document.getElementById("open-add-user-btn");
    const uname = status.username || "—";
    if (sidebarUser) sidebarUser.textContent = uname;
    if (settingsUser) settingsUser.textContent = status.display_name ? `${status.display_name} (${uname})` : uname;
    if (addUserBtn) addUserBtn.classList.toggle("hidden", !status.is_admin);
    const showSignOut = Boolean(status.authenticated);
    logoutBtn.classList.toggle("hidden", !showSignOut);
    if (startLockBtn) startLockBtn.classList.toggle("hidden", !showSignOut);
    if (trayLock) {
      trayLock.textContent = status.authenticated ? "🔒" : "🔓";
      const lockLabel = status.authenticated ? `Signed in as ${uname}` : "Not signed in";
      trayLock.title = lockLabel;
      trayLock.setAttribute("aria-label", lockLabel);
    }
  }

  async function checkAuthAndBoot() {
    const status = await api("/api/auth/status");
    state.auth = status;
    if (Array.isArray(status.currencies) && status.currencies.length) {
      state.currencies = status.currencies;
    }
    populateOnboardingCurrencies(status.default_currency || "USD");
    updateAuthChrome(status);

    if (status.needs_setup) {
      showLoginOverlay(true, "setup");
      return;
    }
    if (!status.authenticated) {
      showLoginOverlay(true, "signin");
      return;
    }
    await loadInitialData();
    showLoginOverlay(false);
  }

  async function confirmDiscardBudgetsIfDirty() {
    if (state.activeTab !== "budget" || !budgetsDirty) return true;
    const ok = await openConfirmModal(
      "Discard Unsaved Budget Changes?",
      "You have unsaved budget limit changes. Continuing will discard them.",
      "Discard"
    );
    if (ok) budgetsDirty = false;
    return ok;
  }

  /* Navigation */
  async function switchTab(tab) {
    if (tab !== state.activeTab) {
      const ok = await confirmDiscardBudgetsIfDirty();
      if (!ok) return;
    }
    state.activeTab = tab;
    syncActiveTabDom(tab);
    setStartMenuOpen(false);
    await runSafe(() => refreshActiveTab());
  }

  async function loadInitialData() {
    updateMonthUi();
    const [catsRes, accRes, setRes] = await Promise.all([
      api("/api/categories"),
      api("/api/accounts"),
      api("/api/settings"),
    ]);
    state.categories = catsRes.categories;
    state.accounts = accRes.accounts;
    state.settings = setRes;
    if (Array.isArray(setRes.currencies) && setRes.currencies.length) {
      state.currencies = setRes.currencies;
    }
    applyCurrency({
      code: setRes.currency,
      symbol: setRes.currency_symbol,
      decimals: setRes.currency_decimals,
      name: setRes.currency_name,
    });
    populateFilterDropdowns();
    await refreshActiveTab();
  }

  async function refreshActiveTab() {
    updateMonthUi();
    if (state.activeTab === "overview") {
      await loadOverview();
    } else if (state.activeTab === "transactions") {
      await loadTransactionsTab();
    } else if (state.activeTab === "budget") {
      await loadBudgetsTab();
    } else if (state.activeTab === "goals") {
      await loadGoalsTab();
    } else if (state.activeTab === "analysis") {
      await loadAnalysisTab();
    } else if (state.activeTab === "settings") {
      await loadSettingsTab();
    }
  }

  /* Overview */
  async function loadOverview() {
    const seq = ++overviewRequestSeq;
    const dash = await api(`/api/dashboard?month=${encodeURIComponent(state.month)}`);
    if (seq !== overviewRequestSeq) return;
    state.dashboard = dash;
    if (!state.accounts.length) {
      state.accounts = dash.accounts;
    } else {
      const byId = new Map(dash.accounts.map((a) => [a.id, a]));
      state.accounts = state.accounts.map((a) => byId.get(a.id) || a);
      dash.accounts.forEach((a) => {
        if (!state.accounts.some((x) => x.id === a.id)) state.accounts.push(a);
      });
    }
    applyCurrency({
      code: dash.currency,
      symbol: dash.currency_symbol,
      decimals: dash.currency_decimals,
    });
    renderOverview(dash);
  }

  function renderOverview(dash) {
    const ov = dash.overview;
    const code = esc(state.currency.code);

    // Alerts
    const alertsBox = document.getElementById("overview-alerts");
    const alertHtml = [];
    if (dash.due_recurring_count > 0) {
      alertHtml.push(`
        <div class="alert alert-info">
          <span><span aria-hidden="true">⚡</span> <strong>${dash.due_recurring_count}</strong> recurring monthly item(s) have not been posted for ${esc(dash.month_label)} yet.</span>
          <button type="button" class="btn btn-primary btn-sm" id="banner-post-recurring-btn">Post Due Items</button>
        </div>
      `);
    }
    dash.budgets.warnings.forEach((w) => {
      const cls = w.status === "exceeded" ? "alert-danger" : "alert-warning";
      const icon = w.status === "exceeded" ? "🚨" : "⚠️";
      const msg =
        w.status === "exceeded"
          ? `<strong>${esc(w.category_name)}</strong> exceeded budget (${w.spent_formatted} / ${w.limit_formatted} ${code}, ${w.utilization_pct}%).`
          : `<strong>${esc(w.category_name)}</strong> is at ${w.utilization_pct}% of monthly limit (${w.remaining_formatted} ${code} left).`;
      alertHtml.push(`<div class="alert ${cls}"><span><span aria-hidden="true">${icon}</span> ${msg}</span><button type="button" class="btn btn-ghost btn-sm" data-goto-tab="budget">Review</button></div>`);
    });
    alertsBox.innerHTML = alertHtml.join("");

    const postBtn = document.getElementById("banner-post-recurring-btn");
    if (postBtn) {
      postBtn.addEventListener("click", () =>
        runSafe(() =>
          withSubmitting(postBtn, async () => {
            const res = await api("/api/recurring/apply", {
              method: "POST",
              body: JSON.stringify({ month: state.month }),
            });
            toast(`Posted ${res.applied_count} recurring item(s) for ${dash.month_label}`);
            await loadOverview();
          })
        )
      );
    }

    // KPI Cards
    const incomeBadge = ov.income_is_baseline_estimate
      ? '<span class="badge badge-info">Planned</span>'
      : '<span class="badge badge-ok">Logged</span>';
    const remClass = ov.remaining_balance_units >= 0 ? "text-emerald" : "text-danger";

    document.getElementById("overview-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label"><span>Monthly Income</span>${incomeBadge}</div>
        <div class="kpi-val text-emerald">${ov.effective_income_formatted} <small>${code}</small></div>
        <div class="kpi-sub">Extra income: ${ov.additional_income_formatted} ${code}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label"><span>Monthly Expenses</span><span class="badge">${esc(dash.month_label)}</span></div>
        <div class="kpi-val">${ov.monthly_expenses_formatted} <small>${code}</small></div>
        <div class="kpi-sub">Planned cap: ${dash.budgets.total_planned_formatted} ${code}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label"><span>Remaining Balance</span><span class="badge badge-ok">${ov.savings_rate_pct}% saved</span></div>
        <div class="kpi-val ${remClass}">${ov.remaining_balance_formatted} <small>${code}</small></div>
        <div class="kpi-sub">Target savings: ${dash.budgets.realistic_savings_formatted} ${code}/mo</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label"><span>Liquid Balances</span><span class="badge">Bank + Cash</span></div>
        <div class="kpi-val">${ov.total_liquid_formatted} <small>${code}</small></div>
        <div class="kpi-sub">Bank: ${ov.bank_balance_formatted} · Cash: ${ov.cash_balance_formatted}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label"><span>Net Worth</span><span class="badge">${ov.total_debt_units === 0 ? "Debt-Free" : "After Debt"}</span></div>
        <div class="kpi-val ${ov.net_worth_total_units >= 0 ? "text-emerald" : "text-danger"}">${ov.net_worth_total_formatted} <small>${code}</small></div>
        <div class="kpi-sub">Total debt: ${ov.total_debt_formatted} · Active/mo: ${ov.active_monthly_debt_formatted}</div>
      </div>
    `;

    // Featured Financial Goal Card
    const goal = dash.goals.find((g) => Number(g.progress_pct || 0) < 100) || dash.goals[0];
    const featBox = document.getElementById("featured-goal-card");
    if (goal) {
      const goalPct = Math.min(100, Math.max(0, Math.round(Number(goal.progress_pct || 0))));
      featBox.classList.remove("hidden");
      featBox.innerHTML = `
        <div class="featured-goal-top">
          <div>
            <div class="muted sm">Featured Financial Goal</div>
            <h3 style="margin:2px 0 0">${esc(goal.name)}</h3>
          </div>
          <div class="featured-goal-meta">
            <div class="num" style="font-size:17px;font-weight:700">${goal.current_formatted} / ${goal.target_formatted} ${code}</div>
            <div class="muted sm">${goal.progress_pct}% funded · Monthly: ${goal.monthly_contribution_formatted} ${code} · ETA: <strong>${esc(goal.estimated_completion_label)}</strong></div>
          </div>
        </div>
        <div class="progress-track" role="progressbar" aria-label="${esc(goal.name)} progress" aria-valuenow="${goalPct}" aria-valuemin="0" aria-valuemax="100" aria-valuetext="${goal.progress_pct}%">
          <div class="progress-fill" style="width:${Math.min(100, goal.progress_pct)}%"></div>
        </div>
      `;
    } else {
      featBox.classList.add("hidden");
    }

    // Charts
    window.FinanceCharts.renderIncomeExpenseChart(document.getElementById("chart-income-expense"), dash.monthly_trends, state.currency);
    window.FinanceCharts.renderSpendingDonut(document.getElementById("chart-spending-donut"), dash.spending_breakdown, state.currency);
    window.FinanceCharts.renderNetTrendChart(document.getElementById("chart-net-trend"), dash.monthly_trends, state.currency);
    document.getElementById("donut-subtitle").textContent = `${dash.month_label} spending by category`;

    // Budget Utilization Preview
    const activeBudgets = dash.budgets.items.filter((b) => b.limit_units > 0 || b.spent_units > 0);
    const previewBudgets = (activeBudgets.length ? activeBudgets : dash.budgets.items.slice(0, 4)).slice(0, 6);
    document.getElementById("overview-budget-bars").innerHTML = previewBudgets
      .map((b) => renderBudgetBarHtml(b))
      .join("");

    // Recent Transactions / Getting Started Empty State
    const recentWrap = document.getElementById("overview-recent-tx");
    if (!dash.has_activity) {
      recentWrap.innerHTML = `
        <div class="empty-callout">
          <div>
            <strong>Welcome to myfinance!</strong>
            <div class="muted sm">Your ledger is clean and ready (${ov.bank_balance_formatted} ${code} Bank · ${ov.cash_balance_formatted} ${code} Cash). Log your first transaction or load sample demo data to explore charts.</div>
          </div>
          <div class="row-gap">
            <button type="button" class="btn btn-primary btn-sm" id="empty-add-tx-btn">+ Add Transaction</button>
            <button type="button" class="btn btn-ghost btn-sm" id="empty-load-demo-btn"><span aria-hidden="true">✨</span> Load Sample Data</button>
          </div>
        </div>
      `;
      document.getElementById("empty-add-tx-btn").addEventListener("click", () => openTransactionModal(null, "expense"));
      const demoBtn = document.getElementById("empty-load-demo-btn");
      demoBtn.addEventListener("click", () => handleLoadDemoClick(demoBtn));
    } else if (!dash.recent_transactions.length) {
      recentWrap.innerHTML = `<p class="muted sm">No transactions recorded yet — click <strong>+ Add Transaction</strong> when you spend or receive money.</p>`;
    } else {
      recentWrap.innerHTML = renderTransactionsTableHtml(dash.recent_transactions, true);
    }
  }

  function handleLoadDemoClick(btn) {
    return runSafe(async () => {
      const ok = await openConfirmModal(
        "Load Sample Demo Data",
        "This will add sample accounts, recurring bills, transactions, goals, and a debt into an empty ledger. Continue?",
        "Load Demo Data"
      );
      if (!ok) return;
      await withSubmitting(btn, async () => {
        await api("/api/demo/seed", { method: "POST", body: JSON.stringify({}) });
        toast("Sample demo data loaded");
        await loadInitialData();
      });
    });
  }

  function renderBudgetBarHtml(b) {
    const code = esc(state.currency.code);
    if (b.status === "none" || b.status === "unbudgeted") {
      const badgeCls = b.status === "unbudgeted" ? "badge-info" : "";
      const label = b.status === "unbudgeted" ? "Ad-hoc" : "Manual";
      return `
      <div class="budget-row">
        <div class="budget-row-top">
          <span><span aria-hidden="true">${esc(b.icon)}</span> <strong>${esc(b.category_name)}</strong></span>
          <span class="row-gap">
            <span class="num sm">${b.spent_formatted} ${code} spent (no cap)</span>
            <span class="badge ${badgeCls}">${label}</span>
          </span>
        </div>
        <div class="progress-track" role="progressbar" aria-label="${esc(b.category_name)} budget usage" aria-valuenow="0" aria-valuemin="0" aria-valuemax="100" aria-valuetext="No limit set">
          <div class="progress-fill" style="width:${b.spent_units > 0 ? 100 : 0}%;opacity:${b.spent_units > 0 ? 0.35 : 0}"></div>
        </div>
      </div>
    `;
    }
    const pctClamped = Math.min(100, b.utilization_pct);
    const pctVal = Math.min(100, Math.max(0, Math.round(Number(b.utilization_pct || 0))));
    const fillCls = b.status === "exceeded" ? "exceeded" : b.status === "warning" ? "warning" : "";
    const badgeCls = b.status === "exceeded" ? "badge-exceeded" : b.status === "warning" ? "badge-warning" : "badge-ok";
    const statusLabel = b.status === "exceeded" ? "Over Limit" : b.status === "warning" ? "Near Limit" : "On Track";
    return `
      <div class="budget-row">
        <div class="budget-row-top">
          <span><span aria-hidden="true">${esc(b.icon)}</span> <strong>${esc(b.category_name)}</strong></span>
          <span class="row-gap">
            <span class="num sm">${b.spent_formatted} / ${b.limit_formatted} ${code}</span>
            <span class="badge ${badgeCls}">${b.utilization_pct}% · ${statusLabel}</span>
          </span>
        </div>
        <div class="progress-track" role="progressbar" aria-label="${esc(b.category_name)} budget usage" aria-valuenow="${pctVal}" aria-valuemin="0" aria-valuemax="100" aria-valuetext="${b.utilization_pct}%">
          <div class="progress-fill ${fillCls}" style="width:${pctClamped}%"></div>
        </div>
      </div>
    `;
  }

  /* Transactions Tab */
  function populateFilterDropdowns() {
    const catSel = document.getElementById("filter-category");
    const accSel = document.getElementById("filter-account");
    const ruleCat = document.getElementById("rule-category");
    const prevCat = catSel.value;
    const prevAcc = accSel.value;

    catSel.innerHTML =
      '<option value="">All Categories</option>' +
      state.categories.map((c) => `<option value="${c.id}">${esc(c.icon)} ${esc(c.name)}</option>`).join("");
    catSel.value = prevCat;

    accSel.innerHTML =
      '<option value="">All Accounts</option>' +
      state.accounts.map((a) => `<option value="${a.id}">${esc(a.name)}${a.is_active ? "" : " (Archived)"}</option>`).join("");
    accSel.value = prevAcc;

    if (ruleCat) {
      const prevRuleCat = ruleCat.value;
      ruleCat.innerHTML = state.categories
        .map((c) => `<option value="${c.id}">${esc(c.icon)} ${esc(c.name)} (${c.kind})</option>`)
        .join("");
      if (prevRuleCat) ruleCat.value = prevRuleCat;
    }
  }

  function buildTransactionFilterParams() {
    const scope = document.getElementById("filter-month-scope").value;
    const txType = document.getElementById("filter-type").value;
    const catId = document.getElementById("filter-category").value;
    const accId = document.getElementById("filter-account").value;
    const q = document.getElementById("filter-search").value.trim();

    const params = new URLSearchParams();
    if (scope === "current") params.set("month", state.month);
    if (txType) params.set("tx_type", txType);
    if (catId) params.set("category_id", catId);
    if (accId) params.set("account_id", accId);
    if (q) params.set("q", q);
    return { scope, params };
  }

  async function loadTransactionsTab() {
    const seq = ++txRequestSeq;
    const { params } = buildTransactionFilterParams();

    const [txRes, accRes] = await Promise.all([
      api(`/api/transactions?${params.toString()}`),
      api("/api/accounts"),
    ]);
    if (seq !== txRequestSeq) return;

    state.transactions = txRes.transactions;
    state.accounts = accRes.accounts;
    const code = esc(state.currency.code);

    document.getElementById("tx-accounts-strip").innerHTML = state.accounts
      .filter((a) => a.is_active)
      .map(
        (a) => `
        <div class="account-card">
          <div>
            <div class="muted sm">${esc(a.type.toUpperCase())}</div>
            <div style="font-weight:700">${esc(a.name)}</div>
          </div>
          <div style="text-align:right">
            <div class="num" style="font-size:16px;font-weight:700">${a.balance_formatted} ${code}</div>
            <button type="button" class="btn btn-ghost btn-sm" data-reconcile-account="${a.id}" style="margin-top:4px">Reconcile</button>
          </div>
        </div>
      `
      )
      .join("");

    const summaryBar = document.getElementById("tx-summary-bar");
    let incomeUnits = 0;
    let expenseUnits = 0;
    state.transactions.forEach((t) => {
      if (t.tx_type === "income") incomeUnits += Number(t.amount_units || 0);
      else if (t.tx_type === "expense") expenseUnits += Number(t.amount_units || 0);
    });
    const netUnits = incomeUnits - expenseUnits;
    summaryBar.classList.remove("hidden");
    summaryBar.innerHTML = `
      <div class="tx-summary-item"><span class="muted">Matching Entries</span><strong class="num">${state.transactions.length}</strong></div>
      <div class="tx-summary-item"><span class="muted">Filtered Income</span><strong class="num text-emerald">+${fmtUnits(incomeUnits)} ${code}</strong></div>
      <div class="tx-summary-item"><span class="muted">Filtered Expenses</span><strong class="num text-danger">-${fmtUnits(expenseUnits)} ${code}</strong></div>
      <div class="tx-summary-item"><span class="muted">Net Flow</span><strong class="num ${netUnits >= 0 ? "text-emerald" : "text-danger"}">${netUnits >= 0 ? "+" : ""}${fmtUnits(netUnits)} ${code}</strong></div>
    `;

    const wrap = document.getElementById("transactions-list-wrap");
    if (!state.transactions.length) {
      wrap.innerHTML = '<p class="muted sm">No transactions match your current filters.</p>';
    } else {
      wrap.innerHTML = renderTransactionsTableHtml(state.transactions, false);
    }
  }

  function renderTransactionsTableHtml(list, compact) {
    const code = esc(state.currency.code);
    const rows = list
      .map((t) => {
        const sign = t.tx_type === "expense" ? "-" : t.tx_type === "income" ? "+" : "⇄ ";
        const amtCls = t.tx_type === "expense" ? "text-danger" : t.tx_type === "income" ? "text-emerald" : "text-info";
        const accText = t.tx_type === "transfer" ? `${esc(t.account_name)} → ${esc(t.to_account_name)}` : esc(t.account_name);
        const txLabel = esc(t.description || t.category_name || t.tx_date);
        return `
          <tr>
            <td class="num" data-label="Date">${esc(t.tx_date)}</td>
            <td data-label="Category"><span><span aria-hidden="true">${esc(t.category_icon)}</span> ${esc(t.category_name)}</span></td>
            <td data-label="Description">${esc(t.description) || '<span class="muted">—</span>'}</td>
            <td data-label="Account">${accText}</td>
            <td class="amount-col ${amtCls}" data-label="Amount">${sign}${t.amount_formatted} ${code}</td>
            ${
              compact
                ? ""
                : `<td class="actions-cell" data-label="Actions">
                    <button type="button" class="icon-btn" data-edit-tx="${t.id}" title="Edit" aria-label="Edit transaction ${txLabel}"><span aria-hidden="true">✏️</span></button>
                    <button type="button" class="icon-btn" data-del-tx="${t.id}" title="Delete" aria-label="Delete transaction ${txLabel}"><span aria-hidden="true">🗑</span></button>
                  </td>`
            }
          </tr>
        `;
      })
      .join("");

    return `
      <div class="table-wrap">
        <table class="responsive-table">
          <thead>
            <tr>
              <th>Date</th>
              <th>Category</th>
              <th>Description</th>
              <th>Account</th>
              <th class="amount-col">Amount</th>
              ${compact ? "" : "<th>Actions</th>"}
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    `;
  }

  /* Budget Tab */
  async function loadBudgetsTab() {
    const seq = ++budgetsRequestSeq;
    const saveBtn = document.getElementById("save-budgets-btn");
    if (saveBtn) saveBtn.disabled = true;
    try {
      const scopeEl = document.querySelector('input[name="budget-scope"]:checked');
      const scope = scopeEl ? scopeEl.value : "month";
      const targetMonth = scope === "default" ? "default" : state.month;
      const b = await api(`/api/budgets?month=${encodeURIComponent(targetMonth)}`);
      if (seq !== budgetsRequestSeq) return;
      state.budgets = b;
      applyCurrency({
        code: b.currency,
        symbol: b.currency_symbol,
        decimals: b.currency_decimals,
      });
      renderBudgets(b);
    } catch (err) {
      if (seq === budgetsRequestSeq && saveBtn) {
        const editableCount = state.budgets ? state.budgets.items.filter((item) => item.category_id !== null).length : 0;
        saveBtn.disabled = editableCount === 0;
      }
      throw err;
    }
  }

  function renderBudgets(b) {
    const code = esc(state.currency.code);
    const step = currencyStep();
    budgetsDirty = false;

    const hasOverride = b.items.some((item) => item.is_month_override);
    document.getElementById("reset-budgets-btn").classList.toggle("hidden", !hasOverride);

    document.getElementById("budget-rationale-banner").innerHTML = `
      <span><span aria-hidden="true">💡</span> <strong>Budget Overview:</strong> Confirmed fixed monthly expenses are
      <strong>${b.confirmed_recurring_expenses_formatted} ${code}</strong> out of
      <strong>${b.planned_monthly_income_formatted} ${code}</strong> planned income — leaving
      <strong>${b.realistic_savings_formatted} ${code}/month (${b.savings_capacity_pct}%)</strong>
      in projected savings capacity. Categories set to <code>${currencyPlaceholder()} ${code}</code> act as manual ad-hoc trackers.</span>
    `;

    const savCls = b.realistic_savings_units >= 0 ? "text-emerald" : "text-danger";
    document.getElementById("budget-summary-kpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Planned Income</div>
        <div class="kpi-val text-emerald">${b.planned_monthly_income_formatted} <small>${code}</small></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Total Planned Budget</div>
        <div class="kpi-val">${b.total_planned_formatted} <small>${code}</small></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Actual Spent (${esc(b.month_label)})</div>
        <div class="kpi-val">${b.total_spent_formatted} <small>${code}</small></div>
        <div class="kpi-sub">${b.overall_utilization_pct}% utilized</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Projected Monthly Savings</div>
        <div class="kpi-val ${savCls}">${b.realistic_savings_formatted} <small>${code}</small></div>
        <div class="kpi-sub">${b.savings_capacity_pct}% of income</div>
      </div>
    `;

    const editableCount = b.items.filter((item) => item.category_id !== null).length;
    const saveBtn = document.getElementById("save-budgets-btn");
    if (saveBtn) saveBtn.disabled = editableCount === 0;

    const budgetListEl = document.getElementById("budget-categories-list");
    budgetListEl.innerHTML = b.items
      .map((item) => {
        const isUnbudgeted = item.status === "none" || item.status === "unbudgeted";
        const isUncategorized = item.category_id === null;
        const fillCls = item.status === "exceeded" ? "exceeded" : item.status === "warning" ? "warning" : "";
        const badgeCls =
          item.status === "exceeded"
            ? "badge-exceeded"
            : item.status === "warning"
            ? "badge-warning"
            : item.status === "unbudgeted"
            ? "badge-info"
            : item.status === "none"
            ? ""
            : "badge-ok";
        const badgeText =
          item.status === "none"
            ? "Manual"
            : item.status === "unbudgeted"
            ? "Ad-hoc"
            : `${item.utilization_pct}%`;
        const overrideTag = item.is_month_override ? ' <span class="badge badge-info">Month Override</span>' : "";
        const subText = isUnbudgeted
          ? `Spent: ${item.spent_formatted} ${code} · No limit set`
          : `Spent: ${item.spent_formatted} ${code} · Left: ${item.remaining_formatted} ${code}`;
        const fillWidth = isUnbudgeted ? 0 : Math.min(100, item.utilization_pct);
        const pctVal = isUnbudgeted ? 0 : Math.min(100, Math.max(0, Math.round(Number(item.utilization_pct || 0))));
        const limitCell = isUncategorized
          ? `<div class="muted sm" style="text-align:center">—</div>`
          : `<input type="number" step="${step}" min="0" class="budget-limit-input"
                    data-cat-id="${item.category_id}" aria-label="${esc(item.category_name)} monthly budget limit" value="${fmtFixed(item.limit)}" style="width:100%" />`;
        return `
          <div class="budget-edit-row">
            <div>
              <strong><span aria-hidden="true">${esc(item.icon)}</span> ${esc(item.category_name)}</strong>${overrideTag}
              <div class="muted sm">${subText}</div>
            </div>
            <div>
              ${limitCell}
            </div>
            <div>
              <div class="progress-track" role="progressbar" aria-label="${esc(item.category_name)} budget usage" aria-valuenow="${pctVal}" aria-valuemin="0" aria-valuemax="100" aria-valuetext="${badgeText}">
                <div class="progress-fill ${fillCls}" style="width:${fillWidth}%"></div>
              </div>
            </div>
            <div>
              <span class="badge ${badgeCls}">${badgeText}</span>
            </div>
          </div>
        `;
      })
      .join("");
    budgetListEl.querySelectorAll(".budget-limit-input").forEach((inp) => {
      inp.addEventListener("input", () => {
        budgetsDirty = true;
      });
    });
  }

  /* Goals & Debts Tab */
  async function loadGoalsTab() {
    const seq = ++goalsRequestSeq;
    const [gRes, dRes] = await Promise.all([
      api(`/api/goals?month=${encodeURIComponent(state.month)}`),
      api("/api/debts"),
    ]);
    if (seq !== goalsRequestSeq) return;
    state.goals = gRes.goals;
    state.debts = dRes.debts;
    const code = esc(state.currency.code);

    document.getElementById("goals-grid").innerHTML = state.goals.length
      ? state.goals
          .map(
            (g) => {
              const gPct = Math.min(100, Math.max(0, Math.round(Number(g.progress_pct || 0))));
              return `
          <div class="goal-card">
            <div class="goal-head">
              <div>
                <span class="badge badge-info">${esc(g.category)}</span>
                <h4 style="margin:6px 0 2px">${esc(g.name)}</h4>
              </div>
              <div class="row-gap">
                <button type="button" class="icon-btn" data-edit-goal="${g.id}" title="Edit" aria-label="Edit goal ${esc(g.name)}"><span aria-hidden="true">✏️</span></button>
                <button type="button" class="icon-btn" data-del-goal="${g.id}" title="Delete" aria-label="Delete goal ${esc(g.name)}"><span aria-hidden="true">🗑</span></button>
              </div>
            </div>
            <div class="num" style="font-size:17px;font-weight:700">${g.current_formatted} / ${g.target_formatted} ${code}</div>
            <div class="progress-track" role="progressbar" aria-label="${esc(g.name)} progress" aria-valuenow="${gPct}" aria-valuemin="0" aria-valuemax="100" aria-valuetext="${g.progress_pct}%">
              <div class="progress-fill" style="width:${Math.min(100, g.progress_pct)}%"></div>
            </div>
            <div class="muted sm">
              <div>Progress: <strong>${g.progress_pct}%</strong> · Remaining: <strong>${g.remaining_formatted} ${code}</strong></div>
              <div>Monthly Plan: <strong>${g.monthly_contribution_formatted} ${code}/mo</strong></div>
              <div>Estimated Completion: <strong>${esc(g.estimated_completion_label)}</strong></div>
              ${g.notes ? `<div style="margin-top:4px">${esc(g.notes)}</div>` : ""}
            </div>
            <button type="button" class="btn btn-primary btn-sm" data-contrib-goal="${g.id}">+ Contribute</button>
          </div>
        `;
            }
          )
          .join("")
      : '<p class="muted sm">No financial goals yet.</p>';

    document.getElementById("debts-list").innerHTML = state.debts.length
      ? state.debts
          .map((d) => {
            const statusCls = d.status === "paid" ? "badge-ok" : d.status === "deferred" ? "badge-info" : "badge-warning";
            const dPct = Math.min(100, Math.max(0, Math.round(Number(d.paid_pct || 0))));
            const payBtn =
              d.remaining_units > 0
                ? `<button type="button" class="btn btn-primary btn-sm" data-pay-debt="${d.id}">+ Record Payment</button>`
                : "";
            return `
            <div class="goal-card">
              <div class="goal-head">
                <div>
                  <span class="badge ${statusCls}">${esc(d.status.toUpperCase())}</span>
                  <h4 style="margin:6px 0 2px">${esc(d.name)}</h4>
                </div>
                <div class="row-gap">
                  <button type="button" class="icon-btn" data-edit-debt="${d.id}" title="Edit" aria-label="Edit debt ${esc(d.name)}"><span aria-hidden="true">✏️</span></button>
                  <button type="button" class="icon-btn" data-del-debt="${d.id}" title="Delete" aria-label="Delete debt ${esc(d.name)}"><span aria-hidden="true">🗑</span></button>
                </div>
              </div>
              <div class="num" style="font-size:17px;font-weight:700">${d.remaining_formatted} ${code} <small class="muted">of ${d.total_formatted}</small></div>
              <div class="progress-track" role="progressbar" aria-label="${esc(d.name)} payoff progress" aria-valuenow="${dPct}" aria-valuemin="0" aria-valuemax="100" aria-valuetext="${d.paid_pct}%">
                <div class="progress-fill" style="width:${Math.min(100, d.paid_pct)}%"></div>
              </div>
              <div class="muted sm">
                <div>Monthly Payment: <strong>${d.monthly_payment_formatted} ${code}</strong></div>
                ${d.notes ? `<div style="margin-top:4px">${esc(d.notes)}</div>` : ""}
              </div>
              ${payBtn}
            </div>
          `;
          })
          .join("")
      : '<p class="muted sm">No debts recorded.</p>';
  }

  /* Analysis Tab */
  async function loadAnalysisTab() {
    const seq = ++analysisRequestSeq;
    const a = await api(`/api/analysis?month=${encodeURIComponent(state.month)}`);
    if (seq !== analysisRequestSeq) return;
    state.analysis = a;
    applyCurrency({
      code: a.currency,
      symbol: a.currency_symbol,
      decimals: a.currency_decimals,
    });
    const code = esc(state.currency.code);
    document.getElementById("analysis-subtitle").textContent = `${a.month_label} vs. ${a.prev_month_label}`;

    const deltaTxt =
      a.expense_delta_pct === null
        ? "No prior month baseline"
        : `${a.expense_delta_units >= 0 ? "+" : ""}${a.expense_delta_formatted} ${code} (${a.expense_delta_pct >= 0 ? "+" : ""}${a.expense_delta_pct}%)`;

    const recsHtml = a.recommendations
      .map((r) => {
        const cls =
          r.severity === "danger"
            ? "alert-danger"
            : r.severity === "warning"
            ? "alert-warning"
            : r.severity === "success"
            ? "alert-success"
            : "alert-info";
        return `
          <div class="alert ${cls}" style="align-items:flex-start;flex-direction:column;gap:4px">
            <strong>${esc(r.title)}</strong>
            <span class="sm">${esc(r.detail)}</span>
          </div>
        `;
      })
      .join("");

    const topCatsHtml = a.top_categories.length
      ? `
        <div class="table-wrap">
          <table class="responsive-table">
            <thead>
              <tr>
                <th>Category</th>
                <th class="amount-col">Spent (${code})</th>
                <th class="amount-col">Share</th>
                <th class="amount-col">Prev Month</th>
                <th class="amount-col">Budget Status</th>
              </tr>
            </thead>
            <tbody>
              ${a.top_categories
                .map((c) => {
                  const statusBadge =
                    c.status === "unbudgeted"
                      ? '<span class="badge badge-info">Ad-hoc</span>'
                      : c.status === "none"
                      ? '<span class="badge">Manual</span>'
                      : `<span class="badge badge-${esc(c.status)}">${c.utilization_pct}%</span>`;
                  return `
                <tr>
                  <td data-label="Category"><span aria-hidden="true">${esc(c.icon)}</span> ${esc(c.category_name)}</td>
                  <td class="amount-col" data-label="Spent (${code})">${c.spent_formatted}</td>
                  <td class="amount-col" data-label="Share">${c.share_of_spending_pct}%</td>
                  <td class="amount-col" data-label="Prev Month">${c.prev_spent_formatted}</td>
                  <td class="amount-col" data-label="Budget Status">${statusBadge}</td>
                </tr>
              `;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      `
      : '<p class="muted sm">No expenses logged in this month yet.</p>';

    document.getElementById("analysis-content").innerHTML = `
      <div class="kpi-grid" style="margin-bottom:14px">
        <div class="kpi-card">
          <div class="kpi-label">Savings Rate</div>
          <div class="kpi-val text-emerald">${a.savings_rate_pct}%</div>
          <div class="kpi-sub">Prev month: ${a.prev_savings_rate_pct}%</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Net Saved</div>
          <div class="kpi-val">${a.net_saved_formatted} <small>${code}</small></div>
          <div class="kpi-sub">Income: ${a.income_formatted} ${code}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">Total Expenses</div>
          <div class="kpi-val">${a.expenses_formatted} <small>${code}</small></div>
          <div class="kpi-sub">MoM change: ${deltaTxt}</div>
        </div>
      </div>

      <h4 style="margin:0 0 8px">Analyst Recommendations</h4>
      <div class="alerts-stack" style="margin-bottom:14px">${recsHtml}</div>

      <h4 style="margin:0 0 8px">Category Breakdown &amp; MoM Comparison</h4>
      ${topCatsHtml}
    `;
  }

  /* Settings Tab */
  async function loadSettingsTab() {
    const seq = ++settingsRequestSeq;
    const [recRes, rulesRes, accRes, catRes, setRes, authRes] = await Promise.all([
      api("/api/recurring"),
      api("/api/rules"),
      api("/api/accounts"),
      api("/api/categories"),
      api("/api/settings"),
      api("/api/auth/status"),
    ]);
    if (seq !== settingsRequestSeq) return;
    state.recurring = recRes.recurring;
    state.rules = rulesRes.rules;
    state.accounts = accRes.accounts;
    state.categories = catRes.categories;
    state.settings = setRes;
    state.auth = authRes;
    if (Array.isArray(setRes.currencies) && setRes.currencies.length) {
      state.currencies = setRes.currencies;
    }
    applyCurrency({
      code: setRes.currency,
      symbol: setRes.currency_symbol,
      decimals: setRes.currency_decimals,
      name: setRes.currency_name,
    });
    updateAuthChrome(authRes);
    populateFilterDropdowns();

    const code = esc(state.currency.code);

    // Recurring
    document.getElementById("recurring-list").innerHTML = state.recurring.length
      ? `
      <div class="table-wrap">
        <table class="responsive-table">
          <thead>
            <tr>
              <th>Item</th>
              <th>Type</th>
              <th>Category</th>
              <th>Account / Card</th>
              <th>Started</th>
              <th>Billing Day</th>
              <th>Next Charge</th>
              <th>Last Applied</th>
              <th class="amount-col">Amount</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            ${state.recurring
              .map(
                (r) => `
              <tr>
                <td data-label="Item"><strong>${esc(r.name)}</strong></td>
                <td data-label="Type"><span class="badge ${r.tx_type === "income" ? "badge-ok" : "badge-info"}">${esc(r.tx_type)}</span></td>
                <td data-label="Category"><span aria-hidden="true">${esc(r.category_icon)}</span> ${esc(r.category_name)}</td>
                <td data-label="Account">${esc(r.account_name)}</td>
                <td class="num" data-label="Started">${esc(r.start_date) || '<span class="muted">—</span>'}</td>
                <td class="num" data-label="Billing Day">Day ${r.day_of_month}</td>
                <td class="num" data-label="Next Charge">${r.is_active ? esc(r.next_charge_date) || "—" : '<span class="muted">Paused</span>'}</td>
                <td class="num" data-label="Last Applied">${esc(r.last_applied_month) || '<span class="muted">Never</span>'}</td>
                <td class="amount-col" data-label="Amount">${r.amount_formatted} ${code}</td>
                <td class="actions-cell" data-label="Actions">
                  <button type="button" class="icon-btn" data-edit-rec="${r.id}" title="Edit price, start date, or billing day" aria-label="Edit recurring item ${esc(r.name)}"><span aria-hidden="true">✏️</span></button>
                  <button type="button" class="icon-btn" data-toggle-rec="${r.id}" title="Toggle active" aria-label="${r.is_active ? "Pause" : "Resume"} recurring item ${esc(r.name)}" aria-pressed="${Boolean(r.is_active)}"><span aria-hidden="true">${r.is_active ? "✅" : "⏸"}</span></button>
                  <button type="button" class="icon-btn" data-del-rec="${r.id}" title="Delete" aria-label="Delete recurring item ${esc(r.name)}"><span aria-hidden="true">🗑</span></button>
                </td>
              </tr>
            `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    `
      : '<p class="muted sm">No recurring monthly items yet. Click <strong>+ Add Recurring</strong> to schedule salary, rent, or subscriptions.</p>';

    // Rules
    document.getElementById("rules-list").innerHTML = state.rules
      .map(
        (r) => `
        <span class="rule-tag">
          <code>${esc(r.keyword)}</code> → <span aria-hidden="true">${esc(r.category_icon)}</span> ${esc(r.category_name)}
          <button type="button" data-del-rule="${r.id}" title="Remove rule" aria-label="Remove rule ${esc(r.keyword)}"><span aria-hidden="true">✕</span></button>
        </span>
      `
      )
      .join("");

    // Accounts
    document.getElementById("settings-accounts-list").innerHTML = state.accounts
      .map(
        (a) => `
        <div class="budget-row" style="margin-bottom:6px">
          <div class="budget-row-top">
            <span>
              <strong>${esc(a.name)}</strong>
              <span class="badge">${esc(a.type)}</span>
              ${a.is_active ? "" : '<span class="badge badge-warning">Archived</span>'}
            </span>
            <span class="row-gap">
              <strong class="num">${a.balance_formatted} ${code}</strong>
              <button type="button" class="btn btn-ghost btn-sm" data-edit-account="${a.id}">Edit</button>
              <button type="button" class="btn btn-ghost btn-sm" data-reconcile-account="${a.id}">Reconcile</button>
              <button type="button" class="btn btn-danger btn-sm" data-del-account="${a.id}" title="Delete unused account">Delete</button>
            </span>
          </div>
        </div>
      `
      )
      .join("");

    // Categories
    const catListEl = document.getElementById("settings-categories-list");
    catListEl.innerHTML = state.categories
      .map(
        (c) => `
        <span class="rule-tag">
          <span class="legend-dot" style="background:${safeColor(c.color)}"></span>
          <span aria-hidden="true">${esc(c.icon)}</span> ${esc(c.name)}
          <span class="badge ${c.kind === "income" ? "badge-ok" : "badge-info"}">${esc(c.kind)}</span>
          <button type="button" data-edit-cat="${c.id}" title="Edit category" aria-label="Edit category ${esc(c.name)}"><span aria-hidden="true">✎</span></button>
          <button type="button" data-del-cat="${c.id}" title="Delete category" aria-label="Delete category ${esc(c.name)}"><span aria-hidden="true">✕</span></button>
        </span>
      `
      )
      .join("");
    catListEl.querySelectorAll("[data-edit-cat]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const cat = state.categories.find((c) => c.id === Number(btn.dataset.editCat));
        if (cat) openCategoryModal(cat);
      });
    });
    catListEl.querySelectorAll("[data-del-cat]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.dataset.delCat);
        const cat = state.categories.find((c) => c.id === id);
        const ok = await openConfirmModal(
          "Delete Category",
          `Delete category "${cat ? cat.name : id}"? Existing transactions in this category will become Uncategorized.`,
          "Delete"
        );
        if (!ok) return;
        await runSafe(async () => {
          await api(`/api/categories/${id}`, { method: "DELETE" });
          toast("Category deleted");
          await loadSettingsTab();
        });
      });
    });

    // Profile, Currency, Income, Auto-post
    const dispInp = document.getElementById("setting-display-name");
    if (dispInp) dispInp.value = authRes.display_name || authRes.username || "";

    const curSel = document.getElementById("setting-currency");
    if (curSel && state.currencies.length) {
      curSel.innerHTML = state.currencies
        .map((c) => `<option value="${esc(c.code)}" ${c.code === setRes.currency ? "selected" : ""}>${esc(c.code)} — ${esc(c.name)} (${esc(c.symbol)})</option>`)
        .join("");
    }

    document.getElementById("setting-planned-income").value = fmtFixed(setRes.planned_monthly_income);
    document.getElementById("setting-auto-post").checked = Boolean(setRes.auto_post_recurring);
    renderUsersManagement();
  }

  async function renderUsersManagement() {
    const seq = ++usersRequestSeq;
    const box = document.getElementById("settings-users-list");
    if (!box) return;
    if (!state.auth || !state.auth.is_admin) {
      box.innerHTML = `<p class="muted sm">Standard user account. Each user has an isolated SQLite ledger.</p>`;
      return;
    }
    try {
      const data = await api("/api/users");
      if (seq !== usersRequestSeq) return;
      const usersList = data.users || [];
      box.innerHTML = usersList
        .map((u) => {
          const badge = u.is_admin ? `<span class="badge badge-info">Admin</span>` : `<span class="badge">User</span>`;
          const delBtn =
            u.username !== state.auth.username
              ? `<button type="button" class="btn btn-danger btn-sm" data-del-user="${esc(u.username)}">Delete</button>`
              : "";
          return `
            <div class="list-row">
              <div>
                <strong>${esc(u.display_name || u.username)}</strong>
                <span class="muted sm">(@${esc(u.username)})</span>
                ${badge}
              </div>
              <div class="row-gap">${delBtn}</div>
            </div>
          `;
        })
        .join("");
      box.querySelectorAll("[data-del-user]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const uname = btn.dataset.delUser;
          const ok = await openConfirmModal("Delete User", `Delete user "${uname}" and their isolated database?`, "Delete");
          if (!ok) return;
          await runSafe(async () => {
            await api(`/api/users/${encodeURIComponent(uname)}`, { method: "DELETE" });
            toast(`User ${uname} deleted`);
            await renderUsersManagement();
          });
        });
      });
    } catch (err) {
      if (seq !== usersRequestSeq) return;
      box.innerHTML = `<p class="muted sm">${esc(err.message)}</p>`;
    }
  }

  /* Modals */
  function openModal(title, html) {
    setStartMenuOpen(false);
    if (confirmResolver) {
      const resolve = confirmResolver;
      confirmResolver = null;
      resolve(false);
    }
    const backdrop = document.getElementById("modal-backdrop");
    if (backdrop.classList.contains("hidden")) {
      lastFocusedEl = document.activeElement;
    }
    document.getElementById("modal-title").textContent = title;
    document.getElementById("modal-body").innerHTML = html;
    backdrop.classList.remove("hidden");
    backdrop.setAttribute("aria-hidden", "false");
    syncBackgroundInert();
    const firstFocusable = backdrop.querySelector("#modal-body input, #modal-body select, #modal-body textarea, #modal-body button, #modal-close-btn");
    if (firstFocusable) setTimeout(() => firstFocusable.focus(), 20);
  }

  function closeModal() {
    const backdrop = document.getElementById("modal-backdrop");
    const wasOpen = backdrop && !backdrop.classList.contains("hidden");
    backdrop.classList.add("hidden");
    backdrop.setAttribute("aria-hidden", "true");
    syncBackgroundInert();
    if (confirmResolver) {
      const resolve = confirmResolver;
      confirmResolver = null;
      resolve(false);
    }
    const target = lastFocusedEl;
    lastFocusedEl = null;
    if (!wasOpen) return;
    if (target && document.contains(target) && typeof target.focus === "function" && target.getClientRects().length > 0) {
      target.focus();
    } else {
      const activePanel = document.querySelector(".tab-panel.active");
      const fallback =
        (activePanel && activePanel.querySelector("h1, h2, h3, button:not([disabled]), [tabindex]")) ||
        document.querySelector(".content") ||
        document.body;
      if (fallback) {
        if (!fallback.hasAttribute("tabindex") && !/^(BUTTON|A|INPUT|SELECT|TEXTAREA)$/.test(fallback.tagName)) {
          fallback.setAttribute("tabindex", "-1");
        }
        if (typeof fallback.focus === "function") fallback.focus();
      }
    }
  }

  function openConfirmModal(title, message, confirmLabel = "OK", cancelLabel = "Cancel") {
    return new Promise((resolve) => {
      openModal(
        title,
        `
        <div class="stack-md">
          <p style="margin:0">${esc(message)}</p>
          <div class="row-gap" style="justify-content:flex-end">
            <button type="button" class="btn btn-ghost" id="confirm-cancel-btn">${esc(cancelLabel)}</button>
            <button type="button" class="btn btn-primary" id="confirm-ok-btn">${esc(confirmLabel)}</button>
          </div>
        </div>
        `
      );
      confirmResolver = resolve;
      document.getElementById("confirm-cancel-btn").addEventListener("click", () => {
        if (confirmResolver) {
          const r = confirmResolver;
          confirmResolver = null;
          r(false);
        }
        closeModal();
      });
      document.getElementById("confirm-ok-btn").addEventListener("click", () => {
        if (confirmResolver) {
          const r = confirmResolver;
          confirmResolver = null;
          r(true);
        }
        closeModal();
      });
    });
  }

  function buildAccountSelectOptions(selectedId, fallbackName, includeBalance = false) {
    const code = esc(state.currency.code);
    const activeAccounts = state.accounts.filter((a) => a.is_active);
    const list = activeAccounts.slice();
    const hasSelected = selectedId !== null && selectedId !== undefined && selectedId !== "";
    const numericId = hasSelected ? Number(selectedId) : null;
    if (hasSelected) {
      if (!list.some((a) => a.id === numericId)) {
        const archived = state.accounts.find((a) => a.id === numericId) || {
          id: numericId,
          name: fallbackName || `Account #${numericId}`,
          balance_formatted: "",
          is_active: false,
        };
        list.push(archived);
      }
    }
    return list
      .map((a) => {
        const archivedTag = a.is_active ? "" : " (Archived)";
        const balTag = includeBalance && a.balance_formatted ? ` (${a.balance_formatted} ${code})` : "";
        return `<option value="${a.id}" ${a.id === numericId ? "selected" : ""}>${esc(a.name)}${archivedTag}${balTag}</option>`;
      })
      .join("");
  }

  function openTransactionModal(existing = null, defaultType = "expense") {
    const txType = existing ? existing.tx_type : defaultType;
    const activeAccounts = state.accounts.filter((a) => a.is_active);
    const defaultAccountId = existing ? existing.account_id : (activeAccounts[0] && activeAccounts[0].id) || "";
    const defaultToAccountId = existing && existing.to_account_id ? existing.to_account_id : (activeAccounts[1] && activeAccounts[1].id) || "";
    const code = esc(state.currency.code);
    const step = currencyStep();
    const minAmt = state.currency.decimals === 0 ? "1" : step;

    openModal(
      existing ? "Edit Transaction" : "Add Transaction",
      `
      <form id="tx-form" class="stack-md">
        <div class="seg-control" role="group" aria-label="Transaction type">
          <button type="button" class="seg-btn ${txType === "expense" ? "active" : ""}" aria-pressed="${txType === "expense"}" data-tx-type="expense">Expense</button>
          <button type="button" class="seg-btn ${txType === "income" ? "active" : ""}" aria-pressed="${txType === "income"}" data-tx-type="income">Income</button>
          <button type="button" class="seg-btn ${txType === "transfer" ? "active" : ""}" aria-pressed="${txType === "transfer"}" data-tx-type="transfer">Transfer</button>
        </div>
        <input type="hidden" id="tx-type-input" value="${esc(txType)}" />

        <div class="form-grid-2">
          <label class="field">
            <span>Amount (${code})</span>
            <input type="number" step="${step}" min="${minAmt}" id="tx-amount" value="${existing ? fmtFixed(existing.amount) : ""}" placeholder="${currencyPlaceholder()}" required />
          </label>
          <label class="field">
            <span>Date</span>
            <input type="date" id="tx-date" value="${existing ? esc(existing.tx_date) : todayDateStr()}" required />
          </label>
        </div>

        <label class="field">
          <span>Description</span>
          <input type="text" id="tx-desc" maxlength="500" value="${existing ? esc(existing.description) : ""}" placeholder="e.g. Coffee, Grocery run, Internet bill..." />
          <div id="tx-auto-hint" class="auto-hint"></div>
        </label>

        <label class="field" id="tx-cat-field">
          <span>Category</span>
          <select id="tx-category"></select>
        </label>

        <label class="field">
          <span id="tx-acc-label">Account / Payment Method</span>
          <select id="tx-account">
            ${buildAccountSelectOptions(defaultAccountId, existing ? existing.account_name : "", true)}
          </select>
        </label>

        <label class="field ${txType === "transfer" ? "" : "hidden"}" id="tx-to-acc-field">
          <span>To Account</span>
          <select id="tx-to-account">
            ${buildAccountSelectOptions(defaultToAccountId, existing ? existing.to_account_name : "", false)}
          </select>
        </label>

        <div id="tx-form-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">${existing ? "Save Changes" : "Save Transaction"}</button>
      </form>
      `
    );

    let userManuallyPickedCat = Boolean(existing);
    const typeInput = document.getElementById("tx-type-input");
    const catSelect = document.getElementById("tx-category");
    const catField = document.getElementById("tx-cat-field");
    const toAccField = document.getElementById("tx-to-acc-field");
    const accLabel = document.getElementById("tx-acc-label");
    const descInput = document.getElementById("tx-desc");
    const hintEl = document.getElementById("tx-auto-hint");

    function refreshCatSelect(t) {
      if (t === "transfer") {
        catField.classList.add("hidden");
        toAccField.classList.remove("hidden");
        accLabel.textContent = "From Account";
      } else {
        catField.classList.remove("hidden");
        toAccField.classList.add("hidden");
        accLabel.textContent = "Account / Payment Method";
        const filtered = state.categories.filter((c) => c.kind === t);
        const needsUncat = (existing && existing.category_id === null) || filtered.length === 0;
        const uncatOption = needsUncat
          ? `<option value="" ${!existing || existing.category_id === null ? "selected" : ""}>Uncategorized</option>`
          : "";
        catSelect.innerHTML =
          uncatOption +
          filtered
            .map((c) => `<option value="${c.id}" ${existing && existing.category_id === c.id ? "selected" : ""}>${esc(c.icon)} ${esc(c.name)}</option>`)
            .join("");
      }
    }

    refreshCatSelect(txType);

    document.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn").forEach((b) => {
          const active = b === btn;
          b.classList.toggle("active", active);
          b.setAttribute("aria-pressed", String(active));
        });
        typeInput.value = btn.dataset.txType;
        userManuallyPickedCat = false;
        hintEl.textContent = "";
        refreshCatSelect(btn.dataset.txType);
      });
    });

    catSelect.addEventListener("change", () => {
      userManuallyPickedCat = true;
      hintEl.textContent = "";
    });

    let debounceTimer = null;
    descInput.addEventListener("input", () => {
      clearTimeout(debounceTimer);
      const t = typeInput.value;
      if (t === "transfer" || userManuallyPickedCat) return;
      const q = descInput.value.trim();
      if (q.length < 2) {
        hintEl.textContent = "";
        return;
      }
      debounceTimer = setTimeout(async () => {
        try {
          const res = await api(`/api/categorize?q=${encodeURIComponent(q)}&tx_type=${encodeURIComponent(t)}`);
          const backdrop = document.getElementById("modal-backdrop");
          if (typeInput.value !== t || userManuallyPickedCat || !backdrop || backdrop.classList.contains("hidden")) {
            return;
          }
          if (res.match) {
            catSelect.value = String(res.match.category_id);
            hintEl.textContent = `Auto-selected: ${res.match.category_name} (matched "${res.match.matched_keyword}")`;
          } else {
            hintEl.textContent = "";
          }
        } catch (_err) {
          /* ignore */
        }
      }, 180);
    });

    const form = document.getElementById("tx-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("tx-form-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          const payload = {
            tx_type: typeInput.value,
            amount: document.getElementById("tx-amount").value,
            tx_date: document.getElementById("tx-date").value,
            description: descInput.value.trim(),
            account_id: Number(document.getElementById("tx-account").value),
            category_id: typeInput.value === "transfer" || !catSelect.value ? null : Number(catSelect.value),
            to_account_id: typeInput.value === "transfer" ? Number(document.getElementById("tx-to-account").value) : null,
          };
          if (existing) {
            await api(`/api/transactions/${existing.id}`, { method: "PUT", body: JSON.stringify(payload) });
            toast("Transaction updated");
          } else {
            await api("/api/transactions", { method: "POST", body: JSON.stringify(payload) });
            toast("Transaction saved");
          }
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(async () => {
          if (!["overview", "transactions", "settings"].includes(state.activeTab)) {
            const accRes = await api("/api/accounts");
            state.accounts = accRes.accounts;
          }
          await refreshActiveTab();
        });
      }
    });
  }

  function openGoalModal(existing = null) {
    const code = esc(state.currency.code);
    const step = currencyStep();
    const minAmt = state.currency.decimals === 0 ? "1" : step;
    openModal(
      existing ? "Edit Goal" : "New Financial Goal",
      `
      <form id="goal-form" class="stack-md">
        <label class="field"><span>Goal Name</span><input type="text" id="g-name" maxlength="100" value="${existing ? esc(existing.name) : ""}" required placeholder="e.g. Emergency Fund, Car, Laptop..." /></label>
        <label class="field"><span>Category</span><input type="text" id="g-cat" maxlength="60" value="${existing ? esc(existing.category) : "Savings"}" /></label>
        <div class="form-grid-2">
          <label class="field"><span>Target (${code})</span><input type="number" step="${step}" min="${minAmt}" id="g-target" value="${existing ? fmtFixed(existing.target) : ""}" required /></label>
          <label class="field"><span>Current Saved (${code})</span><input type="number" step="${step}" min="0" id="g-current" value="${existing ? fmtFixed(existing.current) : currencyPlaceholder()}" /></label>
        </div>
        <div class="form-grid-2">
          <label class="field"><span>Monthly Contribution (${code})</span><input type="number" step="${step}" min="0" id="g-monthly" value="${existing ? fmtFixed(existing.monthly_contribution) : currencyPlaceholder()}" /></label>
          <label class="field"><span>Target Month (optional)</span><input type="month" id="g-deadline" value="${existing ? esc(existing.deadline) : ""}" /></label>
        </div>
        <label class="field"><span>Notes</span><input type="text" id="g-notes" maxlength="500" value="${existing ? esc(existing.notes) : ""}" /></label>
        <div id="goal-form-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">${existing ? "Save Goal" : "Create Goal"}</button>
      </form>
      `
    );

    const form = document.getElementById("goal-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("goal-form-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          const payload = {
            name: document.getElementById("g-name").value.trim(),
            category: document.getElementById("g-cat").value.trim(),
            target: document.getElementById("g-target").value,
            current: document.getElementById("g-current").value,
            monthly_contribution: document.getElementById("g-monthly").value,
            deadline: document.getElementById("g-deadline").value,
            notes: document.getElementById("g-notes").value.trim(),
          };
          if (existing) {
            await api(`/api/goals/${existing.id}`, { method: "PUT", body: JSON.stringify(payload) });
            toast("Goal updated");
          } else {
            await api("/api/goals", { method: "POST", body: JSON.stringify(payload) });
            toast("Goal created");
          }
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(() => loadGoalsTab());
      }
    });
  }

  function openContributeModal(goal) {
    const code = esc(state.currency.code);
    const step = currencyStep();
    openModal(
      `Contribute to ${goal.name}`,
      `
      <form id="contrib-form" class="stack-md">
        <p class="muted sm">Current: ${goal.current_formatted} ${code} / Target: ${goal.target_formatted} ${code}</p>
        <label class="field">
          <span>Amount to Add (${code})</span>
          <input type="number" step="${step}" id="contrib-amt" value="${goal.monthly_contribution > 0 ? fmtFixed(goal.monthly_contribution) : ""}" required />
        </label>
        <div id="contrib-form-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">Update Goal Progress</button>
      </form>
      `
    );
    const form = document.getElementById("contrib-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("contrib-form-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          await api(`/api/goals/${goal.id}/contribute`, {
            method: "POST",
            body: JSON.stringify({ amount: document.getElementById("contrib-amt").value }),
          });
          toast("Goal progress updated");
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(() => loadGoalsTab());
      }
    });
  }

  function openDebtModal(existing = null) {
    const code = esc(state.currency.code);
    const step = currencyStep();
    openModal(
      existing ? "Edit Debt" : "Add Debt / Obligation",
      `
      <form id="debt-form" class="stack-md">
        <label class="field"><span>Name</span><input type="text" id="d-name" maxlength="100" value="${existing ? esc(existing.name) : ""}" required /></label>
        <div class="form-grid-2">
          <label class="field"><span>Total (${code})</span><input type="number" step="${step}" min="0" id="d-total" value="${existing ? fmtFixed(existing.total) : ""}" required /></label>
          <label class="field"><span>Remaining (${code})</span><input type="number" step="${step}" min="0" id="d-rem" value="${existing ? fmtFixed(existing.remaining) : ""}" required /></label>
        </div>
        <div class="form-grid-2">
          <label class="field"><span>Monthly (${code})</span><input type="number" step="${step}" min="0" id="d-monthly" value="${existing ? fmtFixed(existing.monthly_payment) : currencyPlaceholder()}" /></label>
          <label class="field">
            <span>Status</span>
            <select id="d-status">
              <option value="active" ${existing && existing.status === "active" ? "selected" : ""}>Active</option>
              <option value="deferred" ${existing && existing.status === "deferred" ? "selected" : ""}>Deferred</option>
              <option value="paid" ${existing && existing.status === "paid" ? "selected" : ""}>Paid</option>
            </select>
          </label>
        </div>
        <label class="field"><span>Notes</span><input type="text" id="d-notes" maxlength="500" value="${existing ? esc(existing.notes) : ""}" /></label>
        <div id="debt-form-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">${existing ? "Save Debt" : "Add Debt"}</button>
      </form>
      `
    );
    const form = document.getElementById("debt-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("debt-form-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          const payload = {
            name: document.getElementById("d-name").value.trim(),
            total: document.getElementById("d-total").value,
            remaining: document.getElementById("d-rem").value,
            monthly_payment: document.getElementById("d-monthly").value,
            status: document.getElementById("d-status").value,
            notes: document.getElementById("d-notes").value.trim(),
          };
          if (existing) {
            await api(`/api/debts/${existing.id}`, { method: "PUT", body: JSON.stringify(payload) });
            toast("Debt updated");
          } else {
            await api("/api/debts", { method: "POST", body: JSON.stringify(payload) });
            toast("Debt added");
          }
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(() => loadGoalsTab());
      }
    });
  }

  function openPayDebtModal(debt) {
    const code = esc(state.currency.code);
    const step = currencyStep();
    const minAmt = state.currency.decimals === 0 ? "1" : step;
    const defaultPay = debt.monthly_payment > 0 ? Math.min(debt.monthly_payment, debt.remaining) : debt.remaining;
    openModal(
      `Record Payment — ${debt.name}`,
      `
      <form id="pay-debt-form" class="stack-md">
        <p class="muted sm">Remaining balance: <strong>${debt.remaining_formatted} ${code}</strong></p>
        <label class="field">
          <span>Payment Amount (${code})</span>
          <input type="number" step="${step}" min="${minAmt}" id="pay-debt-amt" value="${fmtFixed(defaultPay)}" required />
        </label>
        <div id="pay-debt-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">Apply Payment</button>
      </form>
      `
    );
    const form = document.getElementById("pay-debt-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("pay-debt-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          const updated = await api(`/api/debts/${debt.id}/pay`, {
            method: "POST",
            body: JSON.stringify({ amount: document.getElementById("pay-debt-amt").value }),
          });
          toast(updated.status === "paid" ? `${debt.name} marked as paid!` : "Debt payment recorded");
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(() => loadGoalsTab());
      }
    });
  }

  function openReconcileModal(account) {
    const code = esc(state.currency.code);
    const step = currencyStep();
    openModal(
      `Reconcile ${account.name}`,
      `
      <form id="reconcile-form" class="stack-md">
        <p class="muted sm">Adjust your real-world current balance for <strong>${esc(account.name)}</strong> without adding fake expense entries.</p>
        <label class="field">
          <span>Actual Current Balance (${code})</span>
          <input type="number" step="${step}" id="rec-bal" value="${fmtFixed(account.balance)}" required />
        </label>
        <div id="rec-bal-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">Update Balance</button>
      </form>
      `
    );
    const form = document.getElementById("reconcile-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("rec-bal-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          await api(`/api/accounts/${account.id}/reconcile`, {
            method: "POST",
            body: JSON.stringify({ balance: document.getElementById("rec-bal").value }),
          });
          toast(`${account.name} balance updated`);
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(async () => {
          if (!["overview", "transactions", "settings"].includes(state.activeTab)) {
            const accRes = await api("/api/accounts");
            state.accounts = accRes.accounts;
          }
          await refreshActiveTab();
        });
      }
    });
  }

  function openAccountModal(existing = null) {
    const curType = existing ? existing.type : "bank";
    const code = esc(state.currency.code);
    const step = currencyStep();
    openModal(
      existing ? `Edit Account — ${existing.name}` : "Add Account",
      `
      <form id="acc-form" class="stack-md">
        <label class="field"><span>Account Name</span><input type="text" id="a-name" maxlength="100" value="${existing ? esc(existing.name) : ""}" required placeholder="e.g. Savings Account, Credit Card" /></label>
        <label class="field">
          <span>Type</span>
          <select id="a-type">
            <option value="bank" ${curType === "bank" ? "selected" : ""}>Bank</option>
            <option value="cash" ${curType === "cash" ? "selected" : ""}>Cash</option>
            <option value="savings" ${curType === "savings" ? "selected" : ""}>Savings</option>
            <option value="credit_card" ${curType === "credit_card" ? "selected" : ""}>Credit Card</option>
            <option value="wallet" ${curType === "wallet" ? "selected" : ""}>Mobile Wallet</option>
          </select>
        </label>
        ${
          existing
            ? `<label class="inline-check"><input type="checkbox" id="a-active" ${existing.is_active ? "checked" : ""} /><span>Account is active</span></label>`
            : `<label class="field"><span>Opening Balance (${code})</span><input type="number" step="${step}" id="a-bal" value="${currencyPlaceholder()}" required /></label>`
        }
        <div id="acc-form-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">${existing ? "Save Changes" : "Create Account"}</button>
      </form>
      `
    );
    const form = document.getElementById("acc-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("acc-form-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          if (existing) {
            await api(`/api/accounts/${existing.id}`, {
              method: "PUT",
              body: JSON.stringify({
                name: document.getElementById("a-name").value.trim(),
                type: document.getElementById("a-type").value,
                is_active: document.getElementById("a-active").checked,
              }),
            });
            toast("Account updated");
          } else {
            await api("/api/accounts", {
              method: "POST",
              body: JSON.stringify({
                name: document.getElementById("a-name").value.trim(),
                type: document.getElementById("a-type").value,
                initial_balance: document.getElementById("a-bal").value,
              }),
            });
            toast("Account created");
          }
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(() => loadSettingsTab());
      }
    });
  }

  function openCategoryModal(existing = null) {
    const isEdit = Boolean(existing);
    const code = esc(state.currency.code);
    const step = currencyStep();
    openModal(
      isEdit ? "Edit Category" : "Add Custom Category",
      `
      <form id="cat-form" class="stack-md">
        <label class="field"><span>Category Name</span><input type="text" id="c-name" maxlength="100" value="${isEdit ? esc(existing.name) : ""}" required placeholder="e.g. Health & Fitness" /></label>
        <div class="form-grid-3">
          <label class="field">
            <span>Kind</span>
            <select id="c-kind">
              <option value="expense"${!isEdit || existing.kind === "expense" ? " selected" : ""}>Expense</option>
              <option value="income"${isEdit && existing.kind === "income" ? " selected" : ""}>Income</option>
            </select>
          </label>
          <label class="field"><span>Icon</span><input type="text" id="c-icon" value="${isEdit ? esc(existing.icon) : "🏷️"}" maxlength="12" /></label>
          <label class="field"><span>Color</span><input type="color" id="c-color" value="${isEdit ? esc(existing.color) : "#008080"}" /></label>
        </div>
        ${isEdit ? "" : `
        <label class="field" id="c-limit-wrap">
          <span>Default Monthly Limit (${code}, optional)</span>
          <input type="number" step="${step}" min="0" id="c-limit" value="${currencyPlaceholder()}" />
        </label>`}
        <div id="cat-form-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">${isEdit ? "Save Changes" : "Create Category"}</button>
      </form>
      `
    );

    const kindSel = document.getElementById("c-kind");
    const limitWrap = document.getElementById("c-limit-wrap");
    const limitInp = document.getElementById("c-limit");
    if (limitWrap && limitInp) {
      const syncLimitVisibility = () => {
        const hide = kindSel.value !== "expense";
        limitWrap.classList.toggle("hidden", hide);
        limitInp.disabled = hide;
      };
      syncLimitVisibility();
      kindSel.addEventListener("change", syncLimitVisibility);
    }

    const form = document.getElementById("cat-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("cat-form-err");
      errBox.classList.add("hidden");
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          const payload = {
            name: document.getElementById("c-name").value.trim(),
            kind: kindSel.value,
            icon: document.getElementById("c-icon").value.trim() || "•",
            color: document.getElementById("c-color").value,
          };
          if (isEdit) {
            await api(`/api/categories/${existing.id}`, { method: "PUT", body: JSON.stringify(payload) });
            toast("Category updated");
          } else {
            if (kindSel.value === "expense") {
              payload.default_limit = document.getElementById("c-limit").value || "0";
            }
            await api("/api/categories", { method: "POST", body: JSON.stringify(payload) });
            toast("Category created");
          }
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        await runSafe(() => loadSettingsTab());
      }
    });
  }

  function openRecurringModal(existing = null) {
    const activeAccounts = state.accounts.filter((a) => a.is_active);
    const defaultRecAccId = existing ? existing.account_id : (activeAccounts[0] && activeAccounts[0].id) || "";
    const txType = existing ? existing.tx_type : "expense";
    const startDefault = existing ? existing.start_date || "" : todayDateStr();
    const defaultDay = existing ? existing.day_of_month : Number(todayDateStr().split("-")[2]);
    const code = esc(state.currency.code);
    const step = currencyStep();
    const minAmt = state.currency.decimals === 0 ? "1" : step;

    openModal(
      existing ? "Edit Recurring Monthly Item" : "Add Recurring Monthly Item",
      `
      <form id="rec-form" class="stack-md">
        <label class="field"><span>Name</span><input type="text" id="r-name" maxlength="100" value="${existing ? esc(existing.name) : ""}" required placeholder="e.g. Gym Membership, Netflix, Fiber Internet" /></label>
        <div class="form-grid-2">
          <label class="field">
            <span>Type</span>
            <select id="r-type">
              <option value="expense" ${txType === "expense" ? "selected" : ""}>Expense</option>
              <option value="income" ${txType === "income" ? "selected" : ""}>Income</option>
            </select>
          </label>
          <label class="field"><span>Amount (${code})</span><input type="number" step="${step}" min="${minAmt}" id="r-amt" value="${existing ? fmtFixed(existing.amount) : ""}" placeholder="${currencyPlaceholder()}" required /></label>
        </div>
        <div class="form-grid-2">
          <label class="field">
            <span>Category</span>
            <select id="r-cat"></select>
          </label>
          <label class="field">
            <span>Account / Card</span>
            <select id="r-acc">${buildAccountSelectOptions(defaultRecAccId, existing ? existing.account_name : "", false)}</select>
          </label>
        </div>
        <div class="form-grid-2">
          <label class="field"><span>Start Date</span><input type="date" id="r-start" value="${esc(startDefault)}" /></label>
          <label class="field"><span>Billing Day of Month (1–31)</span><input type="number" min="1" max="31" id="r-day" value="${defaultDay}" required /></label>
        </div>
        <label class="field"><span>Notes</span><input type="text" id="r-notes" maxlength="500" value="${existing ? esc(existing.notes) : ""}" placeholder="Optional note (e.g. billed to card/bank)" /></label>
        <label class="inline-check" id="r-sync-wrap">
          <input type="checkbox" id="r-sync-budget" checked />
          <span>Update default Monthly Budget to match active fixed payments</span>
        </label>
        <div id="rec-form-err" class="form-error hidden" role="alert"></div>
        <button type="submit" class="btn btn-primary btn-full">${existing ? "Save Changes" : "Save Recurring Item"}</button>
      </form>
      `
    );

    const typeSel = document.getElementById("r-type");
    const catSel = document.getElementById("r-cat");
    const startInp = document.getElementById("r-start");
    const dayInp = document.getElementById("r-day");

    function refreshRecCategories() {
      const kind = typeSel.value;
      const filtered = state.categories.filter((c) => c.kind === kind);
      const needsUncat = (existing && existing.category_id === null) || filtered.length === 0;
      const uncatOption = needsUncat
        ? `<option value="" ${!existing || existing.category_id === null ? "selected" : ""}>Uncategorized</option>`
        : "";
      catSel.innerHTML =
        uncatOption +
        filtered
          .map((c) => `<option value="${c.id}" ${existing && existing.category_id === c.id ? "selected" : ""}>${esc(c.icon)} ${esc(c.name)}</option>`)
          .join("");
    }

    refreshRecCategories();
    typeSel.addEventListener("change", refreshRecCategories);

    if (!existing) {
      startInp.addEventListener("change", () => {
        if (startInp.value && startInp.value.includes("-")) {
          dayInp.value = Number(startInp.value.split("-")[2]);
        }
      });
    }

    const form = document.getElementById("rec-form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("rec-form-err");
      errBox.classList.add("hidden");
      const shouldSync = Boolean(document.getElementById("r-sync-budget").checked);
      let saved = false;
      await withSubmitting(form, async () => {
        try {
          const payload = {
            name: document.getElementById("r-name").value.trim(),
            tx_type: typeSel.value,
            amount: document.getElementById("r-amt").value,
            category_id: catSel.value ? Number(catSel.value) : null,
            account_id: Number(document.getElementById("r-acc").value),
            start_date: startInp.value,
            day_of_month: Number(dayInp.value),
            notes: document.getElementById("r-notes").value.trim(),
          };
          if (existing) {
            await api(`/api/recurring/${existing.id}`, { method: "PUT", body: JSON.stringify(payload) });
            toast("Recurring item updated");
          } else {
            await api("/api/recurring", { method: "POST", body: JSON.stringify(payload) });
            toast("Recurring item added");
          }
          saved = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.classList.remove("hidden");
        }
      });
      if (saved) {
        closeModal();
        if (shouldSync) {
          try {
            await api("/api/budgets/sync-recurring", { method: "POST", body: JSON.stringify({}) });
          } catch (syncErr) {
            toast(`Recurring item saved, but budget sync failed: ${syncErr.message}`, true);
          }
        }
        await runSafe(() => loadSettingsTab());
      }
    });
  }

  /* Event Wiring */
  function bindEvents() {
    updateTrayClock();
    setInterval(updateTrayClock, 15000);

    document.getElementById("win-maximize-btn").addEventListener("click", () => {
      document.getElementById("main-window").classList.toggle("maximized");
    });

    const startBtn = document.getElementById("start-btn");
    const startMenu = document.getElementById("start-menu");
    startBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const isOpen = !startMenu.classList.contains("hidden");
      setStartMenuOpen(!isOpen, isOpen);
    });

    startBtn.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (startMenu.classList.contains("hidden")) {
          setStartMenuOpen(true);
        }
        const items = getStartMenuItems();
        if (items.length) {
          (e.key === "ArrowUp" ? items[items.length - 1] : items[0]).focus();
        }
      }
    });

    startMenu.addEventListener("keydown", (e) => {
      const items = getStartMenuItems();
      if (!items.length) return;
      const idx = items.indexOf(document.activeElement);
      if (e.key === "ArrowDown") {
        e.preventDefault();
        items[(idx + 1 + items.length) % items.length].focus();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        items[(idx - 1 + items.length) % items.length].focus();
      } else if (e.key === "Home") {
        e.preventDefault();
        items[0].focus();
      } else if (e.key === "End") {
        e.preventDefault();
        items[items.length - 1].focus();
      } else if (e.key === "Tab") {
        setStartMenuOpen(false);
      }
    });

    document.addEventListener("click", (e) => {
      if (!e.target.closest("#start-menu") && !e.target.closest("#start-btn")) {
        setStartMenuOpen(false);
      }
    });

    document.addEventListener("keydown", (e) => {
      const backdrop = document.getElementById("modal-backdrop");
      const loginOverlay = document.getElementById("login-overlay");
      if (e.key === "Tab") {
        if (backdrop && !backdrop.classList.contains("hidden")) {
          handleDialogFocusTrap(document.getElementById("modal-dialog"), e);
        } else if (loginOverlay && !loginOverlay.classList.contains("hidden")) {
          handleDialogFocusTrap(loginOverlay, e);
        }
      } else if (e.key === "Escape") {
        if (startMenu && !startMenu.classList.contains("hidden")) {
          e.preventDefault();
          setStartMenuOpen(false, true);
        } else if (backdrop && !backdrop.classList.contains("hidden")) {
          closeModal();
        }
      } else if (e.altKey && (e.key === "n" || e.key === "N")) {
        const loginHidden = loginOverlay.classList.contains("hidden");
        const modalHidden = backdrop.classList.contains("hidden");
        if (loginHidden && modalHidden) {
          e.preventDefault();
          openTransactionModal(null, "expense");
        }
      }
    });

    document.getElementById("start-add-tx-btn").addEventListener("click", () => {
      setStartMenuOpen(false);
      openTransactionModal(null, "expense");
    });
    document.getElementById("start-post-recurring-btn").addEventListener("click", () => {
      setStartMenuOpen(false);
      runSafe(async () => {
        const res = await api("/api/recurring/apply", {
          method: "POST",
          body: JSON.stringify({ month: state.month }),
        });
        toast(`Posted ${res.applied_count} item(s), skipped ${res.skipped_count} already posted`);
        await refreshActiveTab();
      });
    });
    document.getElementById("start-backup-btn").addEventListener("click", () => {
      setStartMenuOpen(false);
      runSafe(() => downloadExport("/api/export/json", "myfinance-backup.json"));
    });
    document.getElementById("start-print-btn").addEventListener("click", () => {
      setStartMenuOpen(false);
      window.print();
    });
    document.getElementById("start-lock-btn").addEventListener("click", () => {
      setStartMenuOpen(false);
      runSafe(async () => {
        await api("/api/auth/logout", { method: "POST" });
        clearPrivateState();
        await checkAuthAndBoot();
      });
    });

    const loginForm = document.getElementById("login-form");
    const modeSigninBtn = document.getElementById("mode-signin-btn");
    const modeSignupBtn = document.getElementById("mode-signup-btn");
    const loginPwInput = document.getElementById("login-password");
    const loginPwConfirmInput = document.getElementById("login-password-confirm");
    const billsListEl = document.getElementById("reg-bills-list");
    const addBillBtn = document.getElementById("reg-add-bill-btn");
    const regCurrencySel = document.getElementById("reg-currency");

    const billsHeaderEl = document.getElementById("reg-bills-header");

    function updateRegBillsHeader() {
      if (!billsHeaderEl || !billsListEl) return;
      const hasRows = billsListEl.querySelectorAll(".reg-bill-row").length > 0;
      billsHeaderEl.classList.toggle("hidden", !hasRows);
    }

    function addBillRow() {
      if (!billsListEl) return;
      const curCode = regCurrencySel ? regCurrencySel.value : state.currency.code;
      const info = findCurrencyInfo(curCode);
      const row = document.createElement("div");
      row.className = "reg-bill-row";
      row.innerHTML = `
        <input type="text" class="bill-name" maxlength="100" placeholder="Bill (e.g. Rent)" aria-label="Bill name" />
        <input type="number" step="${currencyStep(info.decimals)}" min="0" class="bill-amount" placeholder="${esc(info.code)}" aria-label="Monthly bill amount" />
        <input type="number" min="1" max="31" class="bill-day" value="1" placeholder="Day" aria-label="Billing day of month (1 to 31)" title="Billing day of month (1–31; months with fewer days clamp to last day)" />
        <button type="button" class="btn btn-danger btn-sm reg-remove-bill" title="Remove bill" aria-label="Remove bill"><span aria-hidden="true">✕</span></button>
      `;
      row.querySelector(".reg-remove-bill").addEventListener("click", () => {
        row.remove();
        updateRegBillsHeader();
      });
      billsListEl.appendChild(row);
      updateRegBillsHeader();
    }

    if (modeSigninBtn && modeSignupBtn) {
      modeSigninBtn.addEventListener("click", () => setAuthMode("signin"));
      modeSignupBtn.addEventListener("click", () => setAuthMode("signup"));
    }

    if (regCurrencySel) {
      regCurrencySel.addEventListener("change", () => syncOnboardingCurrencyHints(regCurrencySel.value));
    }

    if (addBillBtn && billsListEl) {
      addBillBtn.addEventListener("click", addBillRow);
    }

    loginForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errEl = document.getElementById("login-error");
      errEl.classList.add("hidden");
      await withSubmitting(loginForm, async () => {
        try {
          const username = document.getElementById("login-username").value.trim();
          const password = loginPwInput.value;
          if (authMode === "setup" || authMode === "signup") {
            if (password.length < 8 || password.trim().length === 0) {
              throw new Error("Password must be at least 8 characters and cannot be only spaces");
            }
            if (password !== loginPwConfirmInput.value) {
              throw new Error("Passwords do not match");
            }
            const fixedBills = [];
            for (const row of document.querySelectorAll(".reg-bill-row")) {
              const name = row.querySelector(".bill-name").value.trim();
              const amount = row.querySelector(".bill-amount").value.trim();
              const day = row.querySelector(".bill-day").value || "1";
              if (!name && !amount) continue;
              if (!name || !amount) {
                throw new Error("Please complete both the bill name and amount for each bill row, or remove incomplete rows.");
              }
              fixedBills.push({ name, amount, day_of_month: day });
            }
            const endpoint = authMode === "setup" ? "/api/auth/setup" : "/api/auth/register";
            await api(endpoint, {
              method: "POST",
              body: JSON.stringify({
                username,
                password,
                display_name: document.getElementById("register-display-name").value.trim(),
                currency: regCurrencySel ? regCurrencySel.value : "USD",
                bank_balance: document.getElementById("reg-bank").value,
                cash_balance: document.getElementById("reg-cash").value,
                monthly_income: document.getElementById("reg-income").value,
                fixed_bills: fixedBills,
                load_demo: Boolean(document.getElementById("reg-load-demo").checked),
              }),
            });
            setAuthMode("signin");
            if (billsListEl) billsListEl.innerHTML = "";
            updateRegBillsHeader();
            ["register-display-name", "reg-bank", "reg-cash", "reg-income"].forEach((id) => {
              const el = document.getElementById(id);
              if (el) el.value = "";
            });
            const demoChk = document.getElementById("reg-load-demo");
            if (demoChk) demoChk.checked = false;
          } else {
            await api("/api/auth/login", {
              method: "POST",
              body: JSON.stringify({ username, password }),
            });
          }
          loginPwInput.value = "";
          loginPwConfirmInput.value = "";
          await checkAuthAndBoot();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.classList.remove("hidden");
        }
      });
    });

    document.getElementById("logout-btn").addEventListener("click", () =>
      runSafe(async () => {
        await api("/api/auth/logout", { method: "POST" });
        clearPrivateState();
        await checkAuthAndBoot();
      })
    );

    const addUserBtn = document.getElementById("open-add-user-btn");
    if (addUserBtn) {
      addUserBtn.addEventListener("click", () => {
        openModal(
          "Add User",
          `
          <form id="modal-add-user-form" class="stack-md">
            <label class="field"><span>Username (a-z, 0-9, _, -)</span><input type="text" id="u-username" maxlength="32" required placeholder="e.g. alex" /></label>
            <label class="field"><span>Display Name</span><input type="text" id="u-display" maxlength="64" placeholder="Optional" /></label>
            <label class="field"><span>Password (min 8 chars)</span><input type="password" id="u-password" maxlength="1024" required minlength="8" placeholder="Min 8 characters" /></label>
            <div class="modal-actions">
              <button type="button" class="btn btn-ghost" data-close-modal>Cancel</button>
              <button type="submit" class="btn btn-primary">Create User</button>
            </div>
          </form>
        `
        );
        const f = document.getElementById("modal-add-user-form");
        f.addEventListener("submit", async (e) => {
          e.preventDefault();
          await withSubmitting(f, () =>
            runSafe(async () => {
              const pw = document.getElementById("u-password").value;
              if (pw.length < 8 || pw.trim().length === 0) {
                throw new Error("Password must be at least 8 characters and cannot be only spaces");
              }
              await api("/api/users", {
                method: "POST",
                body: JSON.stringify({
                  username: document.getElementById("u-username").value.trim(),
                  display_name: document.getElementById("u-display").value.trim(),
                  password: pw,
                }),
              });
              closeModal();
              toast("User created");
              await renderUsersManagement();
            })
          );
        });
      });
    }

    document.querySelectorAll(".nav-item, .taskbar-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.body.addEventListener("click", (e) => {
      if (e.target.closest("[data-close-modal]")) {
        closeModal();
        return;
      }
      const gotoBtn = e.target.closest("[data-goto-tab]");
      if (gotoBtn) {
        switchTab(gotoBtn.dataset.gotoTab);
        return;
      }
      const editTx = e.target.closest("[data-edit-tx]");
      if (editTx) {
        const id = Number(editTx.dataset.editTx);
        const tx = state.transactions.find((t) => t.id === id);
        if (tx) openTransactionModal(tx);
        return;
      }
      const delTx = e.target.closest("[data-del-tx]");
      if (delTx) {
        runSafe(async () => {
          const ok = await openConfirmModal("Delete Transaction", "Delete this transaction?", "Delete");
          if (!ok) return;
          await api(`/api/transactions/${delTx.dataset.delTx}`, { method: "DELETE" });
          toast("Transaction deleted");
          if (!["overview", "transactions", "settings"].includes(state.activeTab)) {
            const accRes = await api("/api/accounts");
            state.accounts = accRes.accounts;
          }
          await refreshActiveTab();
        });
        return;
      }
      const editAccBtn = e.target.closest("[data-edit-account]");
      if (editAccBtn) {
        const acc = state.accounts.find((a) => a.id === Number(editAccBtn.dataset.editAccount));
        if (acc) openAccountModal(acc);
        return;
      }
      const recBtn = e.target.closest("[data-reconcile-account]");
      if (recBtn) {
        const acc = state.accounts.find((a) => a.id === Number(recBtn.dataset.reconcileAccount));
        if (acc) openReconcileModal(acc);
        return;
      }
      const delAccBtn = e.target.closest("[data-del-account]");
      if (delAccBtn) {
        const acc = state.accounts.find((a) => a.id === Number(delAccBtn.dataset.delAccount));
        runSafe(async () => {
          const ok = await openConfirmModal(
            "Delete Account",
            `Delete account "${acc ? acc.name : delAccBtn.dataset.delAccount}"? Only accounts without transactions or recurring items can be deleted.`,
            "Delete"
          );
          if (!ok) return;
          await api(`/api/accounts/${delAccBtn.dataset.delAccount}`, { method: "DELETE" });
          toast("Account deleted");
          await loadSettingsTab();
        });
        return;
      }
      const editGoal = e.target.closest("[data-edit-goal]");
      if (editGoal) {
        const g = state.goals.find((x) => x.id === Number(editGoal.dataset.editGoal));
        if (g) openGoalModal(g);
        return;
      }
      const delGoal = e.target.closest("[data-del-goal]");
      if (delGoal) {
        runSafe(async () => {
          const ok = await openConfirmModal("Delete Goal", "Delete this financial goal?", "Delete");
          if (!ok) return;
          await api(`/api/goals/${delGoal.dataset.delGoal}`, { method: "DELETE" });
          toast("Goal deleted");
          await loadGoalsTab();
        });
        return;
      }
      const contribGoal = e.target.closest("[data-contrib-goal]");
      if (contribGoal) {
        const g = state.goals.find((x) => x.id === Number(contribGoal.dataset.contribGoal));
        if (g) openContributeModal(g);
        return;
      }
      const editDebt = e.target.closest("[data-edit-debt]");
      if (editDebt) {
        const d = state.debts.find((x) => x.id === Number(editDebt.dataset.editDebt));
        if (d) openDebtModal(d);
        return;
      }
      const payDebt = e.target.closest("[data-pay-debt]");
      if (payDebt) {
        const d = state.debts.find((x) => x.id === Number(payDebt.dataset.payDebt));
        if (d) openPayDebtModal(d);
        return;
      }
      const delDebt = e.target.closest("[data-del-debt]");
      if (delDebt) {
        runSafe(async () => {
          const ok = await openConfirmModal("Delete Debt", "Delete this debt entry?", "Delete");
          if (!ok) return;
          await api(`/api/debts/${delDebt.dataset.delDebt}`, { method: "DELETE" });
          toast("Debt deleted");
          await loadGoalsTab();
        });
        return;
      }
      const editRec = e.target.closest("[data-edit-rec]");
      if (editRec) {
        const item = state.recurring.find((x) => x.id === Number(editRec.dataset.editRec));
        if (item) openRecurringModal(item);
        return;
      }
      const toggleRec = e.target.closest("[data-toggle-rec]");
      if (toggleRec) {
        runSafe(() =>
          withSubmitting(toggleRec, async () => {
            const item = state.recurring.find((x) => x.id === Number(toggleRec.dataset.toggleRec));
            if (item) {
              await api(`/api/recurring/${item.id}`, {
                method: "PUT",
                body: JSON.stringify({ is_active: !item.is_active }),
              });
              await loadSettingsTab();
            }
          })
        );
        return;
      }
      const delRec = e.target.closest("[data-del-rec]");
      if (delRec) {
        runSafe(async () => {
          const ok = await openConfirmModal("Delete Recurring Item", "Delete this recurring monthly item?", "Delete");
          if (!ok) return;
          await api(`/api/recurring/${delRec.dataset.delRec}`, { method: "DELETE" });
          toast("Recurring item deleted");
          await loadSettingsTab();
        });
        return;
      }
      const delRule = e.target.closest("[data-del-rule]");
      if (delRule) {
        runSafe(async () => {
          await api(`/api/rules/${delRule.dataset.delRule}`, { method: "DELETE" });
          toast("Rule removed");
          await loadSettingsTab();
        });
      }
    });

    document.getElementById("prev-month-btn").addEventListener("click", async () => {
      if (!(await confirmDiscardBudgetsIfDirty())) return;
      state.month = shiftMonth(state.month, -1);
      await runSafe(() => refreshActiveTab());
    });
    document.getElementById("next-month-btn").addEventListener("click", async () => {
      if (!(await confirmDiscardBudgetsIfDirty())) return;
      state.month = shiftMonth(state.month, 1);
      await runSafe(() => refreshActiveTab());
    });
    document.getElementById("today-month-btn").addEventListener("click", async () => {
      if (!(await confirmDiscardBudgetsIfDirty())) return;
      state.month = currentMonthStr();
      await runSafe(() => refreshActiveTab());
    });

    document.getElementById("open-add-tx-btn").addEventListener("click", () => openTransactionModal(null, "expense"));
    document.getElementById("tx-tab-add-btn").addEventListener("click", () => openTransactionModal(null, "expense"));
    document.getElementById("quick-expense-btn").addEventListener("click", () => openTransactionModal(null, "expense"));
    document.getElementById("modal-close-btn").addEventListener("click", closeModal);
    document.getElementById("modal-backdrop").addEventListener("click", (e) => {
      if (e.target.id === "modal-backdrop") closeModal();
    });

    ["filter-month-scope", "filter-type", "filter-category", "filter-account"].forEach((id) => {
      document.getElementById(id).addEventListener("change", () => runSafe(loadTransactionsTab));
    });
    let searchTimer = null;
    document.getElementById("filter-search").addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => runSafe(loadTransactionsTab), 200);
    });

    const resetBudgetsBtn = document.getElementById("reset-budgets-btn");
    resetBudgetsBtn.addEventListener("click", () =>
      runSafe(async () => {
        const ok = await openConfirmModal(
          "Reset Monthly Budget",
          `Clear month-specific budget overrides for ${formatMonthLabel(state.month)} and revert to the default template?`,
          "Reset"
        );
        if (!ok) return;
        await withSubmitting(resetBudgetsBtn, async () => {
          await api(`/api/budgets?month=${encodeURIComponent(state.month)}`, { method: "DELETE" });
          toast(`Reset ${formatMonthLabel(state.month)} budgets to default template`);
          await loadBudgetsTab();
        });
      })
    );

    const syncBudgetsBtn = document.getElementById("sync-budgets-btn");
    syncBudgetsBtn.addEventListener("click", () =>
      runSafe(() =>
        withSubmitting(syncBudgetsBtn, async () => {
          await api("/api/budgets/sync-recurring", { method: "POST", body: JSON.stringify({}) });
          toast("Synced default budget limits with active fixed payments");
          await loadBudgetsTab();
        })
      )
    );

    document.querySelectorAll('input[name="budget-scope"]').forEach((radio) => {
      radio.addEventListener("change", async () => {
        if (budgetScopePromptActive) return;
        if (budgetsDirty) {
          budgetScopePromptActive = true;
          const prevScope = state.budgets && state.budgets.month === "default" ? "default" : "month";
          const ok = await openConfirmModal(
            "Discard Unsaved Budget Changes?",
            "You have unsaved budget limit changes. Switching scope will discard them.",
            "Discard"
          );
          if (!ok) {
            const prevRadio = document.querySelector(`input[name="budget-scope"][value="${prevScope}"]`);
            if (prevRadio) prevRadio.checked = true;
            budgetScopePromptActive = false;
            return;
          }
          budgetsDirty = false;
          budgetScopePromptActive = false;
        }
        await runSafe(loadBudgetsTab);
      });
    });

    const saveBudgetsBtn = document.getElementById("save-budgets-btn");
    saveBudgetsBtn.addEventListener("click", () => {
      const inputs = Array.from(document.querySelectorAll(".budget-limit-input"));
      if (!inputs.length) {
        toast("No expense categories available to budget", true);
        return;
      }
      if (!state.budgets || !state.budgets.month) {
        toast("Budgets are still loading", true);
        return;
      }
      for (const inp of inputs) {
        if (!inp.reportValidity()) return;
      }
      const targetMonth = state.budgets.month;
      const isDefault = targetMonth === "default";
      runSafe(async () => {
        await withSubmitting(saveBudgetsBtn, async () => {
          const entries = inputs.map((inp) => ({
            category_id: Number(inp.dataset.catId),
            limit: inp.value.trim() === "" ? "0" : inp.value,
          }));
          await api("/api/budgets", {
            method: "PUT",
            body: JSON.stringify({ month: targetMonth, entries }),
          });
          budgetsDirty = false;
          toast(isDefault ? "Saved default monthly budget template" : `Saved budget limits for ${formatMonthLabel(targetMonth)}`);
        });
        await loadBudgetsTab();
      });
    });

    document.getElementById("open-add-goal-btn").addEventListener("click", () => openGoalModal(null));
    document.getElementById("open-add-debt-btn").addEventListener("click", () => openDebtModal(null));
    document.getElementById("open-add-account-btn").addEventListener("click", () => openAccountModal(null));
    document.getElementById("open-add-category-btn").addEventListener("click", () => openCategoryModal(null));
    document.getElementById("open-add-recurring-btn").addEventListener("click", () => openRecurringModal(null));

    const applyRecBtn = document.getElementById("apply-recurring-btn");
    applyRecBtn.addEventListener("click", () =>
      runSafe(() =>
        withSubmitting(applyRecBtn, async () => {
          const res = await api("/api/recurring/apply", {
            method: "POST",
            body: JSON.stringify({ month: state.month }),
          });
          toast(`Posted ${res.applied_count} item(s), skipped ${res.skipped_count} already posted`);
          await loadSettingsTab();
        })
      )
    );

    const ruleForm = document.getElementById("add-rule-form");
    ruleForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runSafe(() =>
        withSubmitting(ruleForm, async () => {
          await api("/api/rules", {
            method: "POST",
            body: JSON.stringify({
              keyword: document.getElementById("rule-keyword").value.trim(),
              category_id: Number(document.getElementById("rule-category").value),
            }),
          });
          document.getElementById("rule-keyword").value = "";
          toast("Auto-categorization rule added");
          await loadSettingsTab();
        })
      );
    });

    const profileForm = document.getElementById("settings-profile-form");
    profileForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runSafe(() =>
        withSubmitting(profileForm, async () => {
          const res = await api("/api/auth/profile", {
            method: "PUT",
            body: JSON.stringify({ display_name: document.getElementById("setting-display-name").value.trim() }),
          });
          state.auth.display_name = res.display_name;
          updateAuthChrome(state.auth);
          toast("Display name updated");
          await renderUsersManagement();
        })
      );
    });

    const currencyForm = document.getElementById("settings-currency-form");
    currencyForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runSafe(() =>
        withSubmitting(currencyForm, async () => {
          const code = document.getElementById("setting-currency").value;
          const hasActivity = Boolean(
            (state.dashboard && state.dashboard.has_activity) ||
            state.recurring.length > 0 ||
            state.transactions.length > 0
          );
          let requantize = false;
          if (code !== state.currency.code && hasActivity) {
            requantize = await openConfirmModal(
              "Re-quantize Existing Amounts?",
              `You are switching currency from ${state.currency.code} to ${code}. Re-quantize existing stored amounts to ${code}'s decimal precision, or keep existing amounts unchanged?`,
              "Re-quantize",
              "Keep Unchanged"
            );
          }
          const payload = requantize ? { currency: code, requantize: true } : { currency: code };
          const res = await api("/api/settings", {
            method: "PUT",
            body: JSON.stringify(payload),
          });
          applyCurrency({
            code: res.currency,
            symbol: res.currency_symbol,
            decimals: res.currency_decimals,
            name: res.currency_name,
          });
          if (res.sub_unit_drift_warning && !requantize) {
            toast(`Currency updated to ${res.currency}, but existing amounts retain sub-unit remainders.`, true);
          } else {
            toast(`Currency updated to ${res.currency}${requantize ? " (amounts re-quantized)" : ""}`);
          }
          await loadSettingsTab();
        })
      );
    });

    const incomeForm = document.getElementById("settings-income-form");
    incomeForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runSafe(() =>
        withSubmitting(incomeForm, async () => {
          await api("/api/settings", {
            method: "PUT",
            body: JSON.stringify({ planned_monthly_income: document.getElementById("setting-planned-income").value }),
          });
          toast("Planned monthly income updated");
          await loadSettingsTab();
        })
      );
    });

    document.getElementById("setting-auto-post").addEventListener("change", (e) => {
      const target = e.target;
      const checked = target.checked;
      target.disabled = true;
      runSafe(async () => {
        try {
          await api("/api/settings", {
            method: "PUT",
            body: JSON.stringify({ auto_post_recurring: checked }),
          });
          toast(checked ? "Auto-post recurring enabled" : "Auto-post recurring disabled");
        } catch (err) {
          target.checked = !checked;
          throw err;
        } finally {
          target.disabled = false;
        }
      });
    });

    const pwForm = document.getElementById("settings-password-form");
    pwForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runSafe(() =>
        withSubmitting(pwForm, async () => {
          const curPw = document.getElementById("setting-current-password").value;
          const newPw = document.getElementById("setting-new-password").value;
          const confPw = document.getElementById("setting-confirm-password").value;
          if (newPw.length < 8 || newPw.trim().length === 0) {
            throw new Error("New password must be at least 8 characters and cannot be only spaces");
          }
          if (newPw !== confPw) {
            throw new Error("New passwords do not match");
          }
          const res = await api("/api/auth/password", {
            method: "POST",
            body: JSON.stringify({ current_password: curPw, new_password: newPw }),
          });
          document.getElementById("setting-current-password").value = "";
          document.getElementById("setting-new-password").value = "";
          document.getElementById("setting-confirm-password").value = "";
          toast(res.message);
        })
      );
    });

    const loadDemoBtn = document.getElementById("load-demo-btn");
    if (loadDemoBtn) {
      loadDemoBtn.addEventListener("click", () => handleLoadDemoClick(loadDemoBtn));
    }

    document.getElementById("export-csv-btn").addEventListener("click", () => {
      const { scope, params } = buildTransactionFilterParams();
      const qs = params.toString();
      const fname = scope === "current" ? `transactions-${state.month}.csv` : "transactions.csv";
      runSafe(() => downloadExport(`/api/export/csv${qs ? `?${qs}` : ""}`, fname));
    });
    document.getElementById("export-all-csv-btn").addEventListener("click", () => {
      runSafe(() => downloadExport("/api/export/csv", "transactions.csv"));
    });
    document.getElementById("export-json-btn").addEventListener("click", () => {
      runSafe(() => downloadExport("/api/export/json", "myfinance-backup.json"));
    });
    document.getElementById("download-report-btn").addEventListener("click", () => {
      runSafe(() => downloadExport(`/api/export/report?month=${encodeURIComponent(state.month)}`, `report-${state.month}.md`));
    });
    document.getElementById("print-report-btn").addEventListener("click", () => window.print());

    const importJsonBtn = document.getElementById("import-json-btn");
    if (importJsonBtn) {
      importJsonBtn.addEventListener("click", () => {
        document.getElementById("import-json-input").click();
      });
    }

    document.getElementById("import-json-input").addEventListener("change", async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      if (file.size > 5 * 1024 * 1024) {
        toast("Backup file exceeds the 5 MB maximum size limit.", true);
        e.target.value = "";
        return;
      }
      const ok = await openConfirmModal(
        "Restore JSON Backup",
        "Restoring a JSON backup will replace your current accounts, transactions, budgets, and goals. Continue?",
        "Restore"
      );
      if (!ok) {
        e.target.value = "";
        return;
      }
      try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        const res = await api("/api/import/json", { method: "POST", body: JSON.stringify(parsed) });
        toast(`Restored ${res.imported.transactions} transactions and ${res.imported.goals} goals`);
        await loadInitialData();
      } catch (err) {
        toast(`Import failed: ${err.message}`, true);
      } finally {
        e.target.value = "";
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    checkAuthAndBoot().catch((err) => toast(err.message, true));
  });
})();
