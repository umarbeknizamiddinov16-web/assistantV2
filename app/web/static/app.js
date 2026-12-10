(() => {
  "use strict";

  const $ = (s, r = document) => r.querySelector(s);
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const i18n = window.SmartAI18n;
  const telegramWebApp = window.Telegram?.WebApp;
  const t = (text) => i18n.t(text);
  const LOCALES = {
    ru: "ru-RU", uz: "uz-UZ", kk: "kk-KZ", ky: "ky-KG", tg: "tg-TJ", tk: "tk-TM",
  };
  const locale = () => LOCALES[i18n.language] || "ru-RU";
  const CIRC = 2 * Math.PI * 52;
  const formatNumber = (value) => new Intl.NumberFormat(locale()).format(value);

  const state = {
    profile: null, account: null, keywords: [], searching: false, auditVacancyId: "",
    isAdmin: false,
    planReturnView: "app", adminReturnView: "app",
  };
  const savedAdminPageSize = Number(localStorage.getItem("smartai.admin.pageSize"));
  const adminState = {
    page: 1,
    query: "",
    status: "all",
    plan: "all",
    sort: "created_at",
    order: "desc",
    selectedId: "",
    total: 0,
    limit: [10, 25, 50].includes(savedAdminPageSize) ? savedAdminPageSize : 25,
    auditPage: 1,
    auditQuery: "",
    auditAction: "all",
    auditStatus: "all",
    detailRequest: 0,
    safetyUnread: null,
  };
  const siteSettings = { registration_enabled: true, announcement: "" };
  const lunaState = { messages: [], sending: false };
  let adminRefreshTimer = null;
  let adminSafetyRefreshTimer = null;
  let adminRefreshing = false;
  const PLAN_TITLES = { sprint: "Sprint", full_search: "Полный поиск", career_growth: "Карьерный рост" };

  if (telegramWebApp?.initData) {
    telegramWebApp.ready();
    telegramWebApp.expand();
  }

  async function loadAdminSiteSettings() {
    const data = await api("/api/admin/settings");
    $("#admin-registration-enabled").checked = data.registration_enabled;
    $("#admin-announcement").value = data.announcement || "";
    applySiteSettings(data);
  }

  function addLunaMessage(role, text) {
    const message = h("p", {
      class: `admin-luna__message admin-luna__message--${role}`,
      text,
    });
    const log = $("#admin-luna-messages");
    log.append(message);
    log.scrollTop = log.scrollHeight;
  }

  function addLunaProposal(proposal) {
    const card = h("article", { class: "admin-luna__proposal" });
    const status = h("p", { text: proposal.summary });
    const expires = h("small", {
      text: `Подтвердите до ${adminDate(proposal.expires_at) || "истечения срока"}.`,
    });
    const confirmButton = h("button", {
      class: "btn btn--primary", type: "button",
      onClick: () => confirmLunaAction(proposal, status, confirmButton, cancelButton),
    }, "Подтвердить");
    const cancelButton = h("button", {
      class: "btn btn--ghost", type: "button",
      onClick: () => cancelLunaAction(proposal, status, confirmButton, cancelButton),
    }, "Отменить");
    card.append(
      h("p", { text: "Предложение Luna — действие ещё не выполнено:" }),
      status,
      expires,
      h("div", { class: "admin-luna__proposal-actions" }, confirmButton, cancelButton),
    );
    const log = $("#admin-luna-messages");
    log.append(card);
    log.scrollTop = log.scrollHeight;
  }

  async function refreshAfterLunaAction() {
    const tasks = [
      loadAdminUsers(adminState.page),
      loadAdminAudit(),
      loadAdminSiteSettings(),
    ];
    if (adminState.selectedId) tasks.push(loadAdminUser(adminState.selectedId));
    const results = await Promise.allSettled(tasks);
    const failed = results.find((result) => result.status === "rejected");
    if (failed) showMsg($("#admin-msg"), failed.reason.message);
  }

  async function confirmLunaAction(proposal, status, confirmButton, cancelButton) {
    confirmButton.disabled = true;
    cancelButton.disabled = true;
    try {
      const result = await api(`/api/admin/luna/actions/${encodeURIComponent(proposal.id)}/confirm`, {
        method: "POST",
      });
      status.textContent = result.notification_sent === true
        ? "Аккаунт добавлен в чёрный список. Email-уведомление отправлено."
        : result.notification_sent === false
          ? "Аккаунт заблокирован, но email не отправлен. Проверьте настройки почты."
          : result.message || "Действие выполнено.";
      status.classList.add("admin-luna__proposal-status");
      await refreshAfterLunaAction();
    } catch (error) {
      status.textContent = error.message;
      status.setAttribute("role", "alert");
      confirmButton.disabled = false;
      cancelButton.disabled = false;
    }
  }

  async function cancelLunaAction(proposal, status, confirmButton, cancelButton) {
    confirmButton.disabled = true;
    cancelButton.disabled = true;
    try {
      await api(`/api/admin/luna/actions/${encodeURIComponent(proposal.id)}/cancel`, {
        method: "POST",
      });
      status.textContent = "Предложение отменено; никаких изменений не внесено.";
      confirmButton.hidden = true;
      cancelButton.hidden = true;
    } catch (error) {
      status.textContent = error.message;
      status.setAttribute("role", "alert");
      confirmButton.disabled = false;
      cancelButton.disabled = false;
    }
  }

  async function sendLunaMessage(event) {
    event.preventDefault();
    const input = $("#admin-luna-input");
    const message = input.value.trim();
    if (!message || lunaState.sending) return;

    lunaState.sending = true;
    const button = $("#admin-luna-send");
    const error = $("#admin-luna-msg");
    showMsg(error, "");
    addLunaMessage("user", message);
    input.value = "";
    lunaState.messages.push({ role: "user", content: message });
    lunaState.messages = lunaState.messages.slice(-10);
    busy(button, true);
    input.disabled = true;
    try {
      const result = await api("/api/admin/luna/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ messages: lunaState.messages }),
      });
      const reply = result.reply || "Подготовила действие; проверьте предложение ниже.";
      addLunaMessage("assistant", reply);
      lunaState.messages.push({ role: "assistant", content: reply });
      lunaState.messages = lunaState.messages.slice(-10);
      if (result.proposal) addLunaProposal(result.proposal);
    } catch (requestError) {
      showMsg(error, requestError.message);
    } finally {
      lunaState.sending = false;
      busy(button, false);
      input.disabled = false;
      input.focus();
    }
  }

  /* ---------- утилиты ---------- */
  function h(tag, props = {}, ...kids) {
    const el = document.createElement(tag);
    let localizedText;
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") el.className = v;
      else if (k === "text") { el.textContent = t(v); localizedText = v; }
      else if (k.startsWith("on")) el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : ["placeholder", "aria-label", "title"].includes(k) ? t(v) : v);
    }

    const children = kids.flat().filter((kid) => kid != null);
    for (const kid of children) el.append(kid);
    if (localizedText !== undefined && children.length === 0) {
      el.dataset.i18nSource = localizedText;
    }
    return el;
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, { credentials: "same-origin", ...opts });
    let body = null;
    try { body = await res.json(); } catch { /* не JSON */ }
    if (!res.ok) {
      const d = body && body.detail;
      const msg = typeof d === "string" ? d : Array.isArray(d) ? "Проверьте введённые данные." : "Не удалось выполнить запрос.";
      const err = new Error(msg);
      err.status = res.status;
      if (res.status === 401 && !path.startsWith("/api/auth/")) onSessionExpired();
      throw err;
    }
    return body;
  }

  function toast(text) {
    const item = h("div", { class: "toast", text });
    $("#toasts").append(item);
    setTimeout(() => item.remove(), 4200);
  }

  function showMsg(el, text, ok = false) {
    el.textContent = t(text);
    el.classList.toggle("ok", ok);
    el.hidden = !text;
  }

  function busy(btn, on) {
    btn.classList.toggle("is-busy", on);
    btn.disabled = on;
  }

  /* ---------- кольцо совпадения ---------- */
  const tone = (s) => (s >= 70 ? "high" : s >= 40 ? "mid" : "low");
  const verdict = (s) => (s >= 70 ? "Сильное совпадение" : s >= 40 ? "Частичное совпадение" : "Слабое совпадение");

  function animateDial(dial, score, delay = 0) {
    const bar = $(".dial__bar", dial);
    const num = $(".dial__num", dial);
    dial.dataset.tone = tone(score) === "high" ? "" : tone(score);
    const setNum = (v) => { num.replaceChildren(String(v), h("small", { text: "%" })); };
    const target = CIRC * (1 - score / 100);
    if (reduceMotion) { bar.style.strokeDashoffset = target; setNum(score); return; }
    const dur = 1100;
    setTimeout(() => {
      bar.style.transition = `stroke-dashoffset ${dur}ms cubic-bezier(.2,.8,.2,1)`;
      bar.style.strokeDashoffset = target;
      const t0 = performance.now();
      const tick = (t) => {
        const p = Math.min(1, (t - t0) / dur);
        setNum(Math.round(score * (1 - Math.pow(1 - p, 3))));
        if (p < 1) requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    }, delay);
  }

  function makeDial(score) {
    const d = h("div", { class: "dial", role: "img", "aria-label": `Совпадение ${score}%` },
      (() => {
        const ns = "http://www.w3.org/2000/svg";
        const svg = document.createElementNS(ns, "svg");
        svg.setAttribute("viewBox", "0 0 120 120");
        svg.setAttribute("aria-hidden", "true");
        for (const cls of ["dial__track", "dial__bar"]) {
          const c = document.createElementNS(ns, "circle");
          c.setAttribute("class", cls);
          c.setAttribute("cx", "60"); c.setAttribute("cy", "60"); c.setAttribute("r", "52");
          svg.append(c);
        }
        return svg;
      })(),
      h("span", { class: "dial__num", "aria-hidden": "true" }, "0", h("small", { text: "%" })));
    requestAnimationFrame(() => animateDial(d, score, 120));
    return d;
  }

  /* ---------- профиль ---------- */
  function setStatus(id, on, pop = false) {
    const el = $(id);
    el.hidden = !on;
    if (on && pop) { el.classList.remove("pop"); void el.offsetWidth; el.classList.add("pop"); }
  }

  function renderResume(r, pop = false) {
    setStatus("#resume-status", r.has, pop);
    // одно резюме: пока оно есть, зоны загрузки и ввода текста скрыты
    $("#resume-editor").hidden = r.has;
    $("#resume-card").hidden = !r.has;
    if (r.has) {
      $("#resume-name").textContent = r.name || t("Резюме, введённое текстом");
      $("#resume-meta").textContent = `${formatNumber(r.chars)} ${t("символов")}`;
      $("#resume-preview").textContent = r.preview + (r.chars > r.preview.length ? "…" : "");
    }
  }

  function renderFilters(f, options, pop = false) {
    state.keywords = [...f.keywords];
    renderTags();
    setStatus("#filters-status", f.keywords.length > 0 || Boolean(f.country && f.city), pop);

    const countries = options.countries || [];
    const countrySelect = $("#country-select");
    const country = countries.some((item) => item.code === f.country) ? f.country : "UZ";
    countrySelect.replaceChildren(...countries.map((item) =>
      h("option", { value: item.code, text: item.name })));
    countrySelect.value = country;
    countrySelect.onchange = () => { loadCities(countrySelect.value); };
    loadCities(country, f.city || f.location || "");

    buildSeg($("#emp-seg"), "emp", options.employment, f.employment_type || options.employment[0]);
    buildSeg($("#schedule-seg"), "schedule", ["Без ограничений", ...options.schedules],
      f.schedule_type || "Без ограничений");
    $("#no-experience").checked = !!f.no_experience;
  }

  const cityCache = new Map();
  let cityLoadVersion = 0;

  async function loadCities(country, selectedCity = "") {
    const version = ++cityLoadVersion;
    const select = $("#city-select");
    const status = $("#city-status");
    select.disabled = true;
    select.replaceChildren();
    status.textContent = t("Загружаем города…");

    try {
      let cities = cityCache.get(country);
      if (!cities) {
        const result = await api(`/api/locations/cities/${encodeURIComponent(country)}`);
        if (result.country !== country || !Array.isArray(result.cities)) {
          throw new Error("Не удалось загрузить список городов.");
        }
        cities = result.cities;
        cityCache.set(country, cities);
      }
      if (version !== cityLoadVersion) return;

      const options = cities.map((city) =>
        h("option", { value: city.name, text: city.name }));
      const match = cities.find((city) =>
        city.name.toLocaleLowerCase() === selectedCity.toLocaleLowerCase());
      select.replaceChildren(...options);
      select.value = match ? match.name : options[0]?.value || "";
      select.disabled = cities.length === 0;
      status.textContent = "";
    } catch (error) {
      if (version !== cityLoadVersion) return;
      select.replaceChildren();
      select.disabled = true;
      status.textContent = error.message;
    }
  }

  function buildSeg(root, name, values, current, onChange) {
    const selected = String(current ?? "").trim().toLocaleLowerCase();
    root.replaceChildren(...values.map((v) => {
      const input = h("input", {
        type: "radio", name, value: v, checked: v.trim().toLocaleLowerCase() === selected,
      });
      if (onChange) input.addEventListener("change", () => onChange(v));
      return h("label", {}, input, h("span", { text: v.charAt(0).toUpperCase() + v.slice(1) }));
    }));
  }

  const segValue = (name) => ($(`input[name="${name}"]:checked`) || {}).value;

  function applyProfile(p, pop = false) {
    state.profile = p;
    renderResume(p.resume, pop);
    renderFilters(p.filters, p.options, pop);
    $("#resume-next").disabled = !p.resume.has;
    updateUsage();
    updateSearchButton();
    updateChatAvailability();
    updatePremium();
  }

  function applyUsage(usage) {
    if (!state.profile || !usage) return;
    state.profile.usage = usage;
    updateUsage();
    updateSearchButton();
    updateChatAvailability();
  }

  function quotaLine(title, quota) {
    if (!quota) return "";
    const unit = t(quota.unit);
    const daily = `${formatNumber(quota.daily_used)}/${formatNumber(quota.daily_limit)} ${unit} ${t("сегодня")}`;
    if (quota.period_limit == null) return `${t(title)}: ${daily}`;
    return `${t(title)}: ${daily} · ${formatNumber(quota.period_used)}/${formatNumber(quota.period_limit)} ${unit} ${t("за")} ${formatNumber(quota.period_days)} ${t("дней")}`;
  }

  function updateUsage() {
    const usage = state.profile && state.profile.usage;
    for (const selector of ["#usage-summary", "#usage-summary-plans", "#chat-usage"]) {
      $(selector).hidden = !usage;
    }
    if (!usage) return;
    const lines = [
      quotaLine("Поиск вакансий", usage.search),
      quotaLine("Чат с ИИ", usage.chat),
      quotaLine("Глубокий аудит", usage.analysis),
      quotaLine("Голос (резерв по 5 мин)", usage.voice),
    ].filter(Boolean);
    $("#usage-summary").textContent = lines.join(" · ");
    $("#usage-summary-plans").textContent = lines.join(" · ");
    $("#chat-usage").textContent = [
      quotaLine("Чат", usage.chat),
      quotaLine("Голос (резерв по 5 мин)", usage.voice),
    ].filter(Boolean).join(" · ");
  }

  function hasPaidAccess() {
    const expires = state.account && state.account.plan_expires_at
      ? Date.parse(state.account.plan_expires_at) : NaN;
    return !!(state.account && state.account.plan !== "free" && expires > Date.now());
  }

  function applyTheme(theme) {
    const dark = theme === "dark";
    document.body.dataset.theme = dark ? "dark" : "light";
    document.documentElement.style.colorScheme = dark ? "dark" : "light";
    const themeColor = $('meta[name="theme-color"]');
    const appColor = dark ? "#0a1020" : "#f2f5fb";
    if (themeColor) themeColor.content = dark ? appColor : "#2547D0";
    telegramWebApp?.setHeaderColor?.(appColor);
    telegramWebApp?.setBackgroundColor?.(appColor);
  }

  function updateThemeToggle() {
    const dark = document.body.dataset.theme === "dark";
    const label = dark ? "Светлая тема" : "Тёмная тема";
    const description = dark ? "Включить светлую тему" : "Включить тёмную тему";
    $("#theme-toggle-label").textContent = t(label);
    $("#theme-toggle-icon").textContent = dark ? "☀" : "☾";
    $("#theme-toggle").setAttribute("aria-label", t(description));
  }

  function planTitle(plan) {
    return t(PLAN_TITLES[plan] || "Тариф");
  }

  function renderPremiumCountdown() {
    const expires = Date.parse(state.account && state.account.plan_expires_at || "");
    const total = Math.max(0, Math.floor((expires - Date.now()) / 1000));
    const values = {
      "#premium-days": Math.floor(total / 86400),
      "#premium-hours": Math.floor((total % 86400) / 3600),
      "#premium-minutes": Math.floor((total % 3600) / 60),
      "#premium-seconds": total % 60,
    };
    for (const [selector, value] of Object.entries(values)) {
      $(selector).textContent = String(value).padStart(2, "0");
    }
  }

  function updatePremium() {
    const active = hasPaidAccess();
    document.body.dataset.premium = active ? "active" : "free";
    const preferredTheme = localStorage.getItem("smartai-theme") === "dark" ? "dark" : "light";
    applyTheme(preferredTheme);
    updateThemeToggle();
    const expiry = state.account && state.account.plan_expires_at
      ? new Date(state.account.plan_expires_at) : null;
    $("#premium-hub").hidden = !active;
    $("#premium-countdown").hidden = !active;
    if (active) renderPremiumCountdown();
    $("#premium-plan").textContent = active
      ? planTitle(state.account.plan) : "";
    $("#premium-expiry").textContent = expiry && active
      ? `${t("Доступ до")} ${expiry.toLocaleDateString(locale())}` : "";
    $("#plan-status").textContent = active
      ? `${t("Тариф действует до")} ${expiry.toLocaleDateString(locale())}. ${t("Доступ есть и в Telegram-боте.")}`
      : state.profile && state.profile.trial_interview_used
        ? t("Демо-вопрос использован. Выберите тариф, чтобы продолжить подготовку.")
        : t("Бесплатно: подбор вакансий, чат с ИИ через OpenRouter и один пробный вопрос интервью. Для чата добавьте резюме.");
    $("#plans-nav-open").textContent = t(active ? "Мой тариф" : "Тарифы");
    $("#plans-open-home").textContent = t(active ? "Мой тариф" : "Выбрать тариф");
    $("#plans-email").textContent = state.account ? state.account.email : "";
    $("#career-open").textContent = t(active ? "Аудит резюме" : "Аудит резюме · тариф");
    $("#interview-open").textContent = !active && state.profile && state.profile.trial_interview_used
      ? t("Демо-вопрос использован") : t("Начать интервью");
    $("#interview-open").disabled = !active && !!(state.profile && state.profile.trial_interview_used);
  }

  function refreshLocalizedUI() {
    if (state.profile) {
      renderResume(state.profile.resume);
      updateUsage();
      updateSearchButton(true);
    }
    if (state.account) updatePremium();
    updateChatAvailability();
    if (!chatState.sessionId) i18n.setText($("#chat-active-title"), "Новый чат");
  }

  function updateSearchButton(keepStatus = false) {
    const p = state.profile;
    const ready = p && p.resume.has;
    const searchQuota = p && p.usage && p.usage.search;
    const searchAvailable = !searchQuota || searchQuota.daily_remaining > 0;
    $("#search-btn").disabled = !ready || state.searching || !searchAvailable;
    // итоговое сообщение поиска («Ничего не нашли…», причина ошибки) нельзя затирать подсказкой «Запустите поиск»
    if (!keepStatus && !state.searching && !$("#cards").children.length) {
      $("#search-status").textContent = ready && !searchAvailable
        ? "Дневной лимит поиска исчерпан. Лимит обновится в 00:00 UTC."
        : ready
        ? "Всё готово. Запустите поиск."
        : "Добавьте резюме, затем запустите поиск.";
    }
  }

  /* ---------- вкладки резюме ---------- */
  const tabs = [$("#tab-file"), $("#tab-text")];
  function selectTab(i) {
    tabs.forEach((t, j) => {
      t.setAttribute("aria-selected", String(i === j));
      t.tabIndex = i === j ? 0 : -1;
    });
    $("#pane-file").hidden = i !== 0;
    $("#pane-text").hidden = i !== 1;
    if (i === 1) $("#resume-text").focus();
  }
  tabs.forEach((t, i) => {
    t.addEventListener("click", () => selectTab(i));
    t.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") { const j = 1 - i; selectTab(j); tabs[j].focus(); }
    });
  });

  /* ---------- загрузка файла ---------- */
  const drop = $("#drop");
  const fileInput = $("#file");
  drop.addEventListener("pointermove", (e) => {
    const r = drop.getBoundingClientRect();
    drop.style.setProperty("--mx", `${e.clientX - r.left}px`);
    drop.style.setProperty("--my", `${e.clientY - r.top}px`);
  });
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); } });
  ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("is-over"); }));
  ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("is-over"); }));
  drop.addEventListener("drop", (e) => { const f = e.dataTransfer.files[0]; if (f) uploadFile(f); });
  fileInput.addEventListener("change", () => { if (fileInput.files[0]) uploadFile(fileInput.files[0]); fileInput.value = ""; });

  async function uploadFile(file) {
    const msg = $("#resume-msg");
    showMsg(msg, "");
    if (state.profile && state.profile.resume.has) return showMsg(msg, "Резюме уже добавлено. Сначала удалите его.");
    if (!/\.(pdf|docx|txt)$/i.test(file.name)) return showMsg(msg, "Поддерживаются файлы .pdf, .docx и .txt");
    if (file.size > 5 * 1024 * 1024) return showMsg(msg, "Файл слишком большой (максимум 5 МБ)");
    drop.classList.add("is-loading");
    try {
      const p = await api(`/api/resume/file?filename=${encodeURIComponent(file.name)}`, {
        method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file,
      });
      applyProfile(p, true);
      showMsg(msg, `${t("Файл")} «${file.name}» ${t("загружен.")}`, true);
    } catch (e) { showMsg(msg, e.message); }
    finally { drop.classList.remove("is-loading"); }
  }

  $("#save-text").addEventListener("click", async (e) => {
    const btn = e.currentTarget, msg = $("#resume-msg");
    showMsg(msg, "");
    if (state.profile && state.profile.resume.has) return showMsg(msg, "Резюме уже добавлено. Сначала удалите его.");
    busy(btn, true);
    try {
      applyProfile(await api("/api/resume", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: $("#resume-text").value }),
      }), true);
      showMsg(msg, "Резюме сохранено.", true);
    } catch (err) { showMsg(msg, err.message); }
    finally { busy(btn, false); }
  });

  /* ---------- окна: просмотр и удаление ---------- */
  const resumeDialog = $("#resume-dialog");
  const confirmDialog = $("#confirm-dialog");
  const purchaseDialog = $("#purchase-dialog");
  let pinRequestPending = false;

  function openDialog(d) {
    if (typeof d.showModal === "function") d.showModal(); else d.setAttribute("open", "");
  }
  function closeDialog(d) {
    if (typeof d.close === "function") d.close(); else d.removeAttribute("open");
  }
  // клик по затемнённому фону закрывает окно
  [resumeDialog, confirmDialog, purchaseDialog].forEach((d) => d.addEventListener("click", (e) => {
    if (e.target === d && !(d === purchaseDialog && pinRequestPending)) closeDialog(d);
  }));
  purchaseDialog.addEventListener("cancel", (e) => {
    if (pinRequestPending) e.preventDefault();
  });
  $("#purchase-close").addEventListener("click", () => closeDialog(purchaseDialog));

  $("#view-resume").addEventListener("click", async () => {
    const text = $("#resume-dialog-text"), meta = $("#resume-dialog-meta");
    text.textContent = "Загружаем…";
    meta.textContent = "";
    openDialog(resumeDialog);
    try {
      const r = await api("/api/resume");
      text.textContent = r.text;
      meta.textContent = `${r.name || t("Резюме, введённое текстом")} · ${formatNumber(r.chars)} ${t("символов")}`;
    } catch (err) { text.textContent = err.message; }
  });
  $("#resume-dialog-close").addEventListener("click", () => closeDialog(resumeDialog));

  $("#delete-resume").addEventListener("click", () => {
    const r = state.profile && state.profile.resume;
    $("#confirm-text").textContent = `${t("Файл")} «${(r && r.name) || t("Резюме")}» ${t("будет удалён. После этого можно будет добавить одно новое резюме.")}`;
    showMsg($("#confirm-msg"), "");
    openDialog(confirmDialog);
    $("#confirm-no").focus();
  });
  $("#confirm-no").addEventListener("click", () => closeDialog(confirmDialog));

  $("#confirm-yes").addEventListener("click", async (e) => {
    const btn = e.currentTarget, msg = $("#resume-msg");
    showMsg($("#confirm-msg"), "");
    busy(btn, true);
    try {
      const p = await api("/api/resume", { method: "DELETE" });
      $("#resume-text").value = "";
      closeDialog(confirmDialog);
      applyProfile(p, true);
      showMsg(msg, "Резюме удалено. Теперь можно добавить одно новое.", true);
      if (document.body.dataset.view === "onboarding") setStep(2);
    } catch (err) {
      showMsg($("#confirm-msg"), err.message);
    } finally {
      busy(btn, false);
    }
  });

  /* ---------- фильтры ---------- */
  function renderTags() {
    const box = $("#tags"), input = $("#kw-input");
    box.querySelectorAll(".tag").forEach((t) => t.remove());
    state.keywords.forEach((k, i) => {
      box.insertBefore(h("span", { class: "tag" },
        k,
        h("button", { type: "button", "aria-label": `Убрать «${k}»`, onclick: () => { state.keywords.splice(i, 1); renderTags(); input.focus(); } }, "×")
      ), input);
    });
  }

  function addKeywords(raw) {
    raw.split(",").map((s) => s.trim()).filter(Boolean).forEach((k) => {
      if (state.keywords.length < 10 && !state.keywords.some((x) => x.toLowerCase() === k.toLowerCase())) state.keywords.push(k.slice(0, 80));
    });
    renderTags();
  }

  const kw = $("#kw-input");
  kw.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === ",") { e.preventDefault(); addKeywords(kw.value); kw.value = ""; }
    else if (e.key === "Backspace" && !kw.value && state.keywords.length) { state.keywords.pop(); renderTags(); }
  });
  kw.addEventListener("blur", () => { if (kw.value.trim()) { addKeywords(kw.value); kw.value = ""; } });
  $("#tags").addEventListener("click", (e) => { if (e.target === e.currentTarget) kw.focus(); });

  $("#filters-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("button[type=submit]", e.currentTarget), msg = $("#filters-msg");
    if (kw.value.trim()) { addKeywords(kw.value); kw.value = ""; }
    showMsg(msg, "");
    const country = $("#country-select").value;
    const city = $("#city-select").value;
    if (!city) return showMsg(msg, "Выберите город.");
    busy(btn, true);
    try {
      applyProfile(await api("/api/filters", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          keywords: state.keywords, country, city, location: city, employment_type: segValue("emp"),
          schedule_type: segValue("schedule") === "Без ограничений" ? "" : segValue("schedule"),
          no_experience: $("#no-experience").checked,
        }),
      }), true);
      if (document.body.dataset.view === "onboarding") { setView("app"); runSearch(); }
    } catch (err) { showMsg(msg, err.message); }
    finally { busy(btn, false); }
  });

  $("#resume-next").addEventListener("click", () => setStep(3));
  $("#filters-back").addEventListener("click", () => setStep(2));

  /* ---------- поиск ---------- */
  const cards = $("#cards");

  function skeleton() {
    return h("div", { class: "skel", "aria-hidden": "true" }, h("i"), h("div", {}, h("i"), h("i"), h("i")));
  }
  const dropSkeleton = () => { const s = $(".skel", cards); if (s) s.remove(); };

  function insertSorted(el, score) {
    const before = [...cards.children].find((c) => c.classList.contains("skel") || Number(c.dataset.score) < score);
    cards.insertBefore(el, before || null);
  }

  function buildCard(c) {
    const missing = c.missing_skills;
    const matched = c.matched_skills || [];
    const letterBox = h("div", { class: "letter" }, h("div", { class: "letter__in" }));
    const letterBtn = h("button", { class: "btn btn--primary btn--sm", type: "button", "aria-expanded": "false", text: "Письмо" });
    const auditBtn = h(
      "button",
      {
        class: "btn btn--ghost btn--sm",
        type: "button",
        text: hasPaidAccess() ? "Глубокий аудит" : "Глубокий аудит · тариф",
      },
    );
    auditBtn.addEventListener("click", () => {
      state.auditVacancyId = c.id;
      $("#career-role").value = c.title;
      showMsg($("#career-msg"), "");
      $("#career-result").replaceChildren();
      openDialog(careerDialog);
    });
    let loaded = false;

    letterBtn.addEventListener("click", async () => {
      const open = !letterBox.classList.contains("open");
      if (open && !loaded) {
        busy(letterBtn, true);
        try {
          const l = await api(`/api/letter/${c.id}`);
          const pre = h("pre", { text: l.text });
          const copy = h("button", { class: "btn btn--ghost btn--sm", type: "button", text: "Скопировать письмо" });
          const copyLetter = async () => {
            try { await navigator.clipboard.writeText(l.text); }
            catch { const r = document.createRange(); r.selectNodeContents(pre); const s = getSelection(); s.removeAllRanges(); s.addRange(r); document.execCommand("copy"); s.removeAllRanges(); }
            i18n.setText(copy, "Скопировано");
            setTimeout(() => i18n.setText(copy, "Скопировать письмо"), 1800);
          };
          copy.addEventListener("click", copyLetter);
          const links = [];
          if (l.contacts && l.contacts.telegram) {
            links.push(h("a", { class: "btn btn--primary btn--sm", href: `https://t.me/${encodeURIComponent(l.contacts.telegram)}?text=${encodeURIComponent(l.text)}`, target: "_blank", rel: "noopener", text: "Написать HR в Telegram" }));
          } else if (l.contacts && l.contacts.email) {
            const subject = `Отклик: ${l.title}`;
            links.push(h("a", { class: "btn btn--primary btn--sm", href: `mailto:${encodeURIComponent(l.contacts.email)}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(l.text)}`, text: "Отправить на email" }));
          } else if (l.url) {
            await copyLetter();
            links.push(h("span", { class: "muted", text: "Письмо скопировано. Откройте вакансию и вставьте отклик." }));
            links.push(h("a", { class: "btn btn--primary btn--sm", href: l.url, target: "_blank", rel: "noopener", text: "Перейти к вакансии и вставить отклик" }));
          }
          if (l.url && l.contacts && (l.contacts.telegram || l.contacts.email)) {
            links.push(h("a", { class: "btn btn--ghost btn--sm", href: l.url, target: "_blank", rel: "noopener", text: "Исходная вакансия" }));
          }
          $(".letter__in", letterBox).append(h("div", { class: "letter__box" }, pre, copy, h("div", { class: "letter__actions" }, links)));
          loaded = true;
        } catch (e) { toast(e.message); return; }
        finally { busy(letterBtn, false); }
      }
      letterBox.classList.toggle("open", open);
      letterBtn.setAttribute("aria-expanded", String(open));
      i18n.setText(letterBtn, open ? "Скрыть письмо" : "Письмо");
    });

    return h("article", { class: "card", "data-score": c.match_score },
      h("div", { class: "card__top" },
        makeDial(c.match_score),
        h("div", { class: "card__title" },
          h("h3", {}, h("a", { href: `/?vacancy=${encodeURIComponent(c.id)}`, "data-vacancy": c.id, text: c.title })),
          h("span", { class: "muted", text: c.company || "Компания не указана" }),
          h("span", { class: "verdict", "data-tone": tone(c.match_score), text: verdict(c.match_score) }))),
      missing.length
        ? h("div", {}, h("div", { class: "card__label", text: "Не хватает в резюме" }),
            h("ul", { class: "chips" }, missing.map((m) => h("li", { class: "chip chip--miss", text: m }))))
        : h("p", { class: "card__ok", text: "Ключевые требования закрыты" }),
      matched.length ? h("div", {}, h("div", { class: "card__label", text: "Уже подходит" }),
        h("ul", { class: "chips" }, matched.map((m) => h("li", { class: "chip chip--ok", text: m })))) : null,
      h("div", { class: "card__actions" },
          h("a", { class: "btn btn--ghost btn--sm", href: `/?vacancy=${encodeURIComponent(c.id)}`, "data-vacancy": c.id, text: "Полное описание" }),
        letterBtn,
          auditBtn,
        c.url ? h("a", { class: "btn btn--ghost btn--sm", href: c.url, target: "_blank", rel: "noopener", text: "Открыть источник" }) : null),
      letterBox);
  }

  function salaryText(salary) {
    if (!salary) return "Не указана";
    const amount = (value) => value == null ? "" : formatNumber(value);
    const range = salary.from != null && salary.to != null
        ? `${amount(salary.from)}–${amount(salary.to)}`
        : salary.from != null ? `от ${amount(salary.from)}`
          : salary.to != null ? `до ${amount(salary.to)}` : "";
    if (!range) return "Не указана";
    return `${range} ${salary.currency || ""}${salary.gross == null ? "" : salary.gross ? " до вычета налогов" : " на руки"}`.trim();
  }

  async function showVacancy(id) {
    if (document.body.dataset.view !== "vacancy") state.returnView = document.body.dataset.view;
    setView("vacancy");
    const detail = $("#vacancy-detail");
    detail.replaceChildren(h("p", { class: "muted", text: "Загружаем описание вакансии…" }));
    try {
        const v = await api(`/api/vacancy/${encodeURIComponent(id)}`);
        const published = v.published_at ? new Date(v.published_at) : null;
        const publishedText = published && !Number.isNaN(published.getTime())
          ? published.toLocaleDateString("ru-RU") : "Не указана";
        const meta = [
          ["Компания", v.company],
          ["Местоположение", v.location],
          ["Зарплата", salaryText(v.salary)],
          ["Опыт работы", v.experience],
          ["Занятость", v.employment],
          ["График", v.schedule],
          ["Опубликована", publishedText],
          ["Специализация", (v.professional_roles || []).join(", ")],
        ].filter(([, value]) => value);
        detail.replaceChildren(
          h("header", { class: "vacancy-detail__head" },
            h("h1", { id: "vacancy-title", text: v.title }),
            h("span", { class: "muted", text: `Источник: ${v.source || "job board"}` })),
          v.notice ? h("p", { class: "vacancy-notice", text: v.notice }) : null,
          h("dl", { class: "vacancy-detail__meta" },
            meta.map(([label, value]) => h("div", {}, h("dt", { text: label }), h("dd", { text: value })))),
          (v.skills || []).length ? h("section", { class: "vacancy-detail__section" },
            h("h2", { text: "Ключевые навыки" }),
            h("ul", { class: "chips vacancy-detail__skills" }, v.skills.map((skill) => h("li", { class: "chip", text: skill })))) : null,
          h("section", { class: "vacancy-detail__section" },
            h("h2", { text: "Полное описание" }),
            h("p", { class: "vacancy-detail__description", text: v.description || "Работодатель не добавил описание." })),
          v.url ? h("a", { class: "btn btn--primary", href: v.url, target: "_blank", rel: "noopener", text: "Перейти к вакансии" }) : null);
    } catch (e) {
      detail.replaceChildren(
        h("h1", { id: "vacancy-title", text: "Не удалось открыть вакансию" }),
        h("p", { class: "msg", role: "alert", text: e.message }));
    }
  }

  function handleEvent(name, d, stats) {
    const status = $("#search-status");
    if (name === "stage") {
      status.textContent = d.text;
    } else if (name === "plan") {
      stats.total = d.analyzing + d.cached;
      if (d.analyzing) {
        status.textContent = `${t("Анализирую вакансий")}: ${d.analyzing}. ${t("Карточки появляются по мере готовности.")}`;
        for (let i = 0; i < d.analyzing; i++) cards.append(skeleton());
      } else if (d.cached) {
        status.textContent = "Новых вакансий нет. Показываю ранее проанализированные.";
      }
      $("#empty").hidden = true;
    } else if (name === "card") {
      dropSkeleton();
      insertSorted(buildCard(d), d.match_score);
      stats.shown++;
    } else if (name === "failed") {
      dropSkeleton();
      stats.failed++;
    } else if (name === "error") {
      const error = new Error(d.message);
      error.code = d.code;
      throw error;
    } else if (name === "done") {
      cards.querySelectorAll(".skel").forEach((s) => s.remove());
      if (d.shown && d.best_available) status.textContent = `${t("Вакансий выше порога совпадения нет.")} ${t("Показаны наиболее близкие варианты")}: ${d.shown}.`;
      else if (d.shown) status.textContent = `${t("Готово.")} ${t("Показано вакансий")}: ${d.shown}${d.failed ? `, ${t("не удалось проанализировать")}: ${d.failed}` : ""}.`;
      else if (d.failed) status.textContent = "ИИ сейчас недоступен. Попробуйте чуть позже.";
      else if (d.rejected) status.textContent = `${t("Нашли вакансий")}: ${d.rejected}, ${t("но ни одна не подходит под ваше резюме. Измените должности.")}`;
      else status.textContent = "На доступных источниках не нашлось реальных вакансий. Измените должности или город.";
      if (!d.shown) $("#empty").hidden = false;
    }
  }

  async function runSearch() {
    const btn = $("#search-btn"), status = $("#search-status");
    const feedback = $("#search-feedback");
    state.searching = true;
    btn.disabled = true;
    btn.classList.add("is-busy");
    feedback.classList.add("is-searching");
    feedback.classList.remove("is-error");
    cards.replaceChildren();
    $("#empty").hidden = true;
    $("#progress").hidden = false;
    status.textContent = "Сначала ИИ читает ваше резюме…";
    $(".results__bar").scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth", block: "start" });
    const stats = { shown: 0, failed: 0, total: 0 };

    try {
      const res = await fetch("/api/search", { credentials: "same-origin", headers: { Accept: "text/event-stream" } });
      if (res.status === 401) { onSessionExpired(); throw new Error("Сессия истекла. Войдите снова."); }
      if (!res.ok) {
        let d = ""; try { d = (await res.json()).detail; } catch { /* */ }
        throw new Error(typeof d === "string" && d ? d : "Не удалось запустить поиск.");
      }
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let i;
        while ((i = buf.indexOf("\n\n")) !== -1) {
          const block = buf.slice(0, i); buf = buf.slice(i + 2);
          let ev = "message", data = "";
          for (const line of block.split("\n")) {
            if (line.startsWith("event:")) ev = line.slice(6).trim();
            else if (line.startsWith("data:")) data += line.slice(5).trim();
          }
          if (data) handleEvent(ev, JSON.parse(data), stats);
        }
      }
    } catch (e) {
      cards.querySelectorAll(".skel").forEach((s) => s.remove());
      status.textContent = e.message;
      feedback.classList.add("is-error");
      if (!cards.children.length) $("#empty").hidden = false;
    } finally {
      state.searching = false;
      btn.classList.remove("is-busy");
      feedback.classList.remove("is-searching");
      $("#progress").hidden = true;
      updateSearchButton(true);
      lastSync = 0;
      void syncFromServer();
    }
  }
  $("#search-btn").addEventListener("click", runSearch);

  /* ---------- доступ к подготовке и демо-покупка ---------- */
  const careerDialog = $("#career-dialog");
  const interviewDialog = $("#interview-dialog");
  let pinPlan = null;

  function highlightPlan(plan) {
    for (const card of document.querySelectorAll("[data-plan-card]")) {
      card.classList.toggle("is-selected", card.dataset.planCard === plan);
    }
  }

  function openPlans() {
    const view = document.body.dataset.view;
    state.planReturnView = view === "vacancy" ? (state.returnView || "app") : view;
    if (state.planReturnView === "plans" || state.planReturnView === "loading" || state.planReturnView === "auth") {
      state.planReturnView = "app";
    }
    updatePremium();
    setView("plans");
  }

  function closePlans() {
    setView(state.planReturnView === "vacancy" ? "app" : state.planReturnView);
  }

  $("#plans-nav-open").addEventListener("click", openPlans);
  $("#plans-open-home").addEventListener("click", openPlans);
  $("#plans-back").addEventListener("click", closePlans);
  $("#theme-toggle").addEventListener("click", () => {
    const theme = document.body.dataset.theme === "dark" ? "light" : "dark";
    localStorage.setItem("smartai-theme", theme);
    applyTheme(theme);
    updateThemeToggle();
  });
  async function requestPlanPin(requestedPlan, btn) {
    if (!PLAN_TITLES[requestedPlan] || pinRequestPending) return;
    const planButtons = [...document.querySelectorAll("[data-plan-buy]")];
    pinPlan = null;
    $("#purchase-content").hidden = false;
    $("#purchase-success").hidden = true;
    $("#purchase-form").hidden = true;
    $("#purchase-pin").value = "";
    $("#purchase-title").textContent = "Подтверждение тарифа";
    $("#purchase-hint").textContent = "Подготавливаем подтверждение…";
    $("#purchase-selected").textContent = `${t("Тариф")} «${t(PLAN_TITLES[requestedPlan])}» ${t("выбран.")}`;
    highlightPlan(requestedPlan);
    showMsg($("#purchase-msg"), "Подготавливаем подтверждение тарифа…", true);
    if (!purchaseDialog.open) openDialog(purchaseDialog);
    pinRequestPending = true;
    $("#purchase-close").disabled = true;
    busy(btn, true);
    planButtons.forEach((button) => { button.disabled = true; });
    try {
      const result = await api("/api/purchase/request", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ plan: requestedPlan }),
      });
      pinPlan = requestedPlan;
      const credentialInput = $("#purchase-pin");
      if (result.password_mode) {
        $("#purchase-title").textContent = t("Подтвердите пароль");
        $("#purchase-label").textContent = t("Пароль демо-активации");
        $("#purchase-submit").textContent = t("Активировать демо-тариф");
        $("#purchase-hint").textContent = t("Введите пароль. Реальная оплата не проводится.");
        credentialInput.type = "password";
        credentialInput.inputMode = "text";
        credentialInput.autocomplete = "current-password";
        credentialInput.maxLength = 128;
        credentialInput.removeAttribute("pattern");
      } else {
        $("#purchase-title").textContent = result.demo_mode ? "Подтвердите PIN" : "Подтвердите email";
        $("#purchase-label").textContent = t("Шестизначный PIN");
        $("#purchase-submit").textContent = t("Подтвердить PIN");
        $("#purchase-hint").textContent = result.demo_mode
          ? t("MVP-режим: письмо не отправляется. Введите любые 6 цифр.")
          : `${t("PIN отправлен на")} ${state.account?.email || t("email аккаунта")}. ${t("Он действует 10 минут.")}`;
        credentialInput.type = "text";
        credentialInput.inputMode = "numeric";
        credentialInput.autocomplete = "one-time-code";
        credentialInput.maxLength = 6;
        credentialInput.pattern = "[0-9]{6}";
      }
      const purchaseMessage = result.password_mode
        ? t("Демо-активация: реальная оплата не проводится.")
        : result.demo_mode
          ? t("Демо-режим: письмо не отправляется. Введите любые 6 цифр для подтверждения тарифа.")
          : `${t("PIN отправлен на")} ${state.account?.email || t("email аккаунта")}. ${t("Это тестовая активация без списания.")}`;
      showMsg($("#purchase-msg"), purchaseMessage, true);
      $("#purchase-form").hidden = false;
      $("#purchase-pin").focus();
    } catch (e) {
      $("#purchase-hint").textContent = "Не удалось подготовить подтверждение тарифа.";
      showMsg($("#purchase-msg"), e.message);
    }
    finally {
      pinRequestPending = false;
      $("#purchase-close").disabled = false;
      busy(btn, false);
      planButtons.forEach((button) => { button.disabled = false; });
    }
  }
  for (const button of document.querySelectorAll("[data-plan-buy]")) {
    button.addEventListener("click", () => requestPlanPin(button.dataset.planBuy, button));
  }

  function runPremiumAction(action) {
    if (!hasPaidAccess() && action !== "chat") {
      openPlans();
      return;
    }
    if (action !== "chat" && (!state.profile || !state.profile.resume || !state.profile.resume.has)) {
      $("#panel-resume").scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth", block: "center" });
      toast("Сначала добавьте резюме — затем можно запускать карьерные инструменты.");
      return;
    }
    if (action === "search") {
      if (state.profile?.usage?.search?.daily_remaining === 0) {
        toast("Дневной лимит поиска исчерпан. Лимит обновится в 00:00 UTC.");
        return;
      }
      if (state.searching) {
        toast("Поиск уже выполняется.");
      } else {
        $("#search-btn").click();
      }
      return;
    }
    const buttons = {
      audit: $("#career-open"),
      interview: $("#interview-open"),
      chat: $("#chat-open"),
    };
    const button = buttons[action];
    if (button && !button.disabled) button.click();
  }
  document.querySelectorAll("[data-premium-action]").forEach((button) => {
    button.addEventListener("click", () => runPremiumAction(button.dataset.premiumAction));
  });

  $("#purchase-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("button[type=submit]", e.currentTarget);
    if (!pinPlan) {
      showMsg($("#purchase-msg"), "Сначала нажмите «Купить тариф» и получите PIN.");
      return;
    }
    busy(btn, true);
    showMsg($("#purchase-msg"), "");
    try {
      const credential = $("#purchase-pin").value;
      const p = await api("/api/purchase/confirm", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(
          $("#purchase-pin").type === "password"
            ? { password: credential }
            : { pin: credential.trim() },
        ),
      });
      state.profile = p;
      state.account = p.account;
      updateUsage();
      updateSearchButton();
      updateChatAvailability();
      updatePremium();
      pinPlan = null;
      $("#purchase-pin").value = "";
      const expires = p.account.plan_expires_at
        ? new Date(p.account.plan_expires_at).toLocaleDateString("ru-RU") : "";
      $("#purchase-success-message").textContent =
        `Тариф «${PLAN_TITLES[p.account.plan] || "Тариф"}» активирован${expires ? ` до ${expires}` : ""}. Это демонстрационная активация — деньги не списаны.`;
      $("#purchase-content").hidden = true;
      $("#purchase-success").hidden = false;
      $("#purchase-success-close").focus();
    } catch (err) { showMsg($("#purchase-msg"), err.message); }
    finally { busy(btn, false); }
  });
  $("#purchase-success-close").addEventListener("click", () => {
    closeDialog(purchaseDialog);
    closePlans();
  });

  $("#career-open").addEventListener("click", () => {
    if (!hasPaidAccess()) {
      openPlans();
      return;
    }
    state.auditVacancyId = "";
    $("#career-role").value = "";
    showMsg($("#career-msg"), "");
    $("#career-result").replaceChildren();
    openDialog(careerDialog);
  });
  $("#career-close").addEventListener("click", () => closeDialog(careerDialog));
  $("#career-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#career-submit");
    busy(btn, true);
    showMsg($("#career-msg"), "");
    $("#career-result").replaceChildren(h("p", { class: "muted", text: "Сравниваю резюме с требованиями…" }));
    try {
      const result = await api("/api/career/audit", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_role: $("#career-role").value.trim(),
          vacancy_id: state.auditVacancyId,
        }),
      });
      lastSync = 0;
      void syncFromServer();
      state.auditVacancyId = "";
      const section = (title, items) => h("section", { class: "career-result__section" },
        h("h3", { text: title }), items.length ? h("ul", {}, items.map((x) => h("li", { text: x }))) : h("p", { class: "muted", text: "Нет данных." }));
      const questionTypes = { technical: "Технический", behavioral: "HR/поведенческий", case: "Практический кейс" };
      const questions = (result.interview_questions || []).map((q) =>
        `${questionTypes[q.type] || "Вопрос"}: ${q.question}${q.focus ? ` — акцент: ${q.focus}` : ""}`);
      $("#career-result").replaceChildren(
        section("Сильные стороны", result.strengths || []),
        section("Пробелы в навыках", result.missing_skills || []),
        section("Что подтянуть в первую очередь", result.priority_plan || []),
        section("Вероятные вопросы интервью", questions));
    } catch (err) {
      $("#career-result").replaceChildren();
      showMsg($("#career-msg"), err.message);
    } finally { busy(btn, false); }
  });

  function addInterviewTranscript(role, text) {
    const cls = role === "user" ? "chat__msg chat__msg--user" : "chat__msg chat__msg--ai";
    $("#interview-live-log").append(h("div", { class: cls, text }));
    $("#interview-live-log").scrollTop = $("#interview-live-log").scrollHeight;
  }

  function renderInterviewHistory(sessions) {
    const list = $("#interview-history-list");
    if (!sessions.length) {
      list.replaceChildren(h("p", { class: "muted", text: "Завершённые интервью появятся здесь." }));
      return;
    }
    list.replaceChildren(...sessions.map((session) => {
      const date = session.completed_at ? new Date(session.completed_at) : null;
      const dateText = date && !Number.isNaN(date.getTime()) ? date.toLocaleString("ru-RU") : "Дата не указана";
      const turns = session.turns || [];
      const transcript = session.transcript || [];
      const score = session.summary && session.summary.average_score != null
        ? `Средняя оценка: ${session.summary.average_score}/100`
        : "Оценка не выставлялась";
      const details = h("details", { class: "interview-history__item" },
        h("summary", {}, `${session.target || "Тренировка интервью"} · ${dateText}`),
        h("p", { class: "interview-history__meta", text: `${session.mode === "voice" ? "Голосовое" : "Текстовое"} · ${score}` }));
      if (session.summary?.recommendations) {
        details.append(h("p", { class: "interview-history__turn", text: session.summary.recommendations }));
      }
      for (const turn of turns) {
        details.append(h("div", { class: "interview-history__turn" },
          h("strong", { text: `Вопрос${turn.category ? ` · ${turn.category}` : ""}` }),
          h("p", { text: turn.question || "" }),
          h("strong", { text: "Ваш ответ" }),
          h("p", { text: turn.answer || "" }),
          h("p", { text: `Оценка: ${turn.score ?? "—"}/100. ${turn.feedback || ""}` }),
          turn.stronger_answer ? h("p", { text: `Как усилить: ${turn.stronger_answer}` }) : null));
      }
      for (const message of transcript) {
        details.append(h("div", { class: "interview-history__turn" },
          h("strong", { text: message.role === "user" ? "Вы" : "ИИ" }),
          h("p", { text: message.text || "" })));
      }
      return details;
    }));
  }

  async function loadInterviewHistory() {
    const list = $("#interview-history-list");
    list.replaceChildren(h("p", { class: "muted", text: "Загружаем историю…" }));
    try {
      const result = await api("/api/interview/history");
      renderInterviewHistory(result.sessions || []);
    } catch (error) {
      list.replaceChildren();
      showMsg($("#interview-msg"), error.message);
    }
  }

  $("#interview-history-toggle").addEventListener("click", async () => {
    const section = $("#interview-history");
    section.hidden = !section.hidden;
    $("#interview-history-toggle").setAttribute("aria-expanded", String(!section.hidden));
    if (!section.hidden) await loadInterviewHistory();
  });

  $("#interview-open").addEventListener("click", async () => {
    showMsg($("#interview-msg"), "");
    $("#interview-session").hidden = true;
    $("#interview-live-panel").hidden = true;
    $("#interview-live-start").hidden = true;
    $("#interview-live-log").replaceChildren();
    $("#interview-feedback").replaceChildren();
    $("#interview-answer").value = "";
    $("#interview-answer-form").hidden = false;
    $("#interview-start").hidden = false;
    i18n.setText($("#interview-start"), "Начать голосовое интервью");
    $("#interview-history").hidden = true;
    $("#interview-history-toggle").setAttribute("aria-expanded", "false");
    openDialog(interviewDialog);
    try {
      await interviewVoiceStop;
      const session = await api("/api/interview/session");
      if (session.active) {
        $("#interview-question").textContent = session.question;
        $("#interview-session").hidden = false;
        $("#interview-start").hidden = true;
        $("#interview-live-start").hidden = false;
        for (const message of session.voice_transcript || []) addInterviewTranscript(message.role, message.text);
        if (session.free_trial) {
          if (state.profile) state.profile.trial_interview_used = true;
          updatePremium();
          showMsg($("#interview-msg"), "Пробный вопрос активен. Подключитесь голосом или ответьте текстом.", true);
        }
      }
    } catch (e) { showMsg($("#interview-msg"), e.message); }
  });
  $("#interview-close").addEventListener("click", () => closeDialog(interviewDialog));
  interviewDialog.addEventListener("close", () => {
    if (voiceState.mode === "interview") interviewVoiceStop = stopVoiceChat();
  });
  $("#interview-start").addEventListener("click", async () => {
    const btn = $("#interview-start");
    busy(btn, true);
    showMsg($("#interview-msg"), "");
    $("#interview-feedback").replaceChildren(h("p", { class: "muted", text: "ИИ готовит вопрос по вашему резюме…" }));
    try {
      const r = await api("/api/interview/start", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target_role: $("#interview-role").value.trim() }),
      });
      applyUsage(r.usage);
      $("#interview-question").textContent = r.question;
      $("#interview-session").hidden = false;
      $("#interview-start").hidden = true;
      $("#interview-live-log").replaceChildren();
      $("#interview-live-panel").hidden = false;
      $("#interview-live-start").hidden = true;
      $("#interview-live-status").textContent = t("Подключаемся к голосовому интервью…");
      if (r.free_trial) {
        if (state.profile) state.profile.trial_interview_used = true;
        updatePremium();
        showMsg($("#interview-msg"), "Пробный вопрос: ИИ задаст его вслух и разберёт ответ.", true);
      }
      if (!await startVoiceSession("interview")) {
        $("#interview-live-start").hidden = false;
        $("#interview-answer").focus();
      }
    } catch (e) {
      showMsg($("#interview-msg"), e.message);
      $("#interview-feedback").replaceChildren();
    } finally { busy(btn, false); }
  });
  $("#interview-live-start").addEventListener("click", async () => {
    $("#interview-live-start").hidden = true;
    $("#interview-live-panel").hidden = false;
    if (!await startVoiceSession("interview")) $("#interview-live-start").hidden = false;
  });
  $("#interview-text-mode").addEventListener("click", async () => {
    if (voiceState.mode === "interview") await stopVoiceChat();
    $("#interview-answer-form").hidden = false;
    $("#interview-answer").focus();
  });
  $("#interview-finish").addEventListener("click", async () => {
    const btn = $("#interview-finish");
    busy(btn, true);
    try {
      const transcript = voiceState.mode === "interview"
        ? await stopVoiceChat({ persist: false })
        : [];
      await api("/api/interview/finish", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ messages: transcript }),
      });
      $("#interview-live-panel").hidden = true;
      $("#interview-answer-form").hidden = true;
      $("#interview-live-start").hidden = true;
      $("#interview-start").hidden = false;
      i18n.setText($("#interview-start"), "Начать новое интервью");
      i18n.setText($("#interview-question"), "Интервью завершено. Расшифровка сохранена в истории.");
      showMsg($("#interview-msg"), "Интервью сохранено в вашем аккаунте.", true);
      if (!$("#interview-history").hidden) await loadInterviewHistory();
    } catch (error) { showMsg($("#interview-msg"), error.message); }
    finally { busy(btn, false); }
  });
  $("#interview-answer-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#interview-submit"), answer = $("#interview-answer").value.trim();
    if (!answer) return showMsg($("#interview-msg"), "Введите ответ.");
    busy(btn, true);
    showMsg($("#interview-msg"), "");
    try {
      const r = await api("/api/interview/answer", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ answer }),
      });
      applyUsage(r.usage);
      const feedback = h("div", {},
        h("p", {}, h("strong", { text: `Оценка ответа: ${r.score}/100` })),
        h("p", { text: r.feedback }),
        h("h3", { text: "Как усилить ответ" }),
        h("p", { text: r.stronger_answer }));
      if (r.notice) feedback.append(h("p", { class: "muted", text: r.notice }));
      if (r.done) {
        feedback.append(h("h3", { text: `Итог: ${r.summary.average_score}/100` }),
          h("p", { text: r.summary.recommendations }));
        i18n.setText($("#interview-question"), hasPaidAccess()
          ? "Сессия завершена." : "Сессия завершена. Продолжить можно в Sprint.");
        $("#interview-start").hidden = false;
        i18n.setText($("#interview-start"), "Начать новое интервью");
        updatePremium();
        await loadInterviewHistory();
      } else {
        feedback.append(h("h3", { text: "Следующий вопрос" }), h("p", { text: r.next_question }));
        $("#interview-question").textContent = r.next_question;
      }
      $("#interview-feedback").replaceChildren(feedback);
      $("#interview-answer").value = "";
      if (r.done) $("#interview-answer-form").hidden = true;
    } catch (err) { showMsg($("#interview-msg"), err.message); }
    finally { busy(btn, false); }
  });

  /* ---------- экраны и шаги ---------- */
  function setView(v) {
    document.body.dataset.view = v;
    $("#vacancy-page").hidden = v !== "vacancy";
    $("#plans-page").hidden = v !== "plans";
    $("#admin-page").hidden = v !== "admin";
    if (v === "admin" && !adminSafetyRefreshTimer) {
      adminSafetyRefreshTimer = window.setInterval(() => {
        if (document.body.dataset.view === "admin") void loadAdminSafetyAlerts();
      }, 30_000);
    } else if (v !== "admin" && adminSafetyRefreshTimer) {
      window.clearInterval(adminSafetyRefreshTimer);
      adminSafetyRefreshTimer = null;
    }
    window.scrollTo({ top: 0 });
  }

  function adminDate(value) {
    const date = value ? new Date(value) : null;
    return date && !Number.isNaN(date.getTime()) ? date.toLocaleString(locale()) : "—";
  }

  function renderAdminOverview(data) {
    const metrics = [
      ["Аккаунты", data.accounts, "◎"],
      ["Чёрный список", data.blocked_accounts, "⊘"],
      ["Активные тарифы", data.active_subscriptions, "✦"],
      ["Вакансии в базе", data.vacancies, "⌕"],
      ["Резюме", data.resumes, "▤"],
      ["Связаны с Telegram", data.telegram_accounts, "↗"],
      ["Сообщения чата", data.chat_messages, "☷"],
      ["Записи аудита", data.audit_events, "≋"],
      ["Новые аккаунты · 7 дней", data.new_accounts_7d, "↗"],
    ];
    $("#admin-metrics").replaceChildren(...metrics.map(([label, value, icon]) =>
      h("div", { class: "admin-metric" },
        h("div", { class: "admin-metric__top" },
          h("span", { text: label }),
          h("span", { class: "admin-metric__icon", "aria-hidden": "true" }, icon)),
        h("strong", { text: formatNumber(value) }))));
  }

  async function loadAdminHealth() {
    const health = $("#admin-health");
    try {
      const data = await api("/api/admin/health");
      const status = (available) => available ? "Настроено" : "Не настроено";
      const providers = [
        ["OpenAI", data.providers.openai],
        ["OpenRouter", data.providers.openrouter],
        ["Adzuna", data.providers.adzuna],
        ["Jooble", data.providers.jooble],
        ["JSearch", data.providers.jsearch],
        ["SerpApi", data.providers.serpapi],
        ["Telegram", data.providers.telegram],
      ];
      health.replaceChildren(
        h("div", { class: "admin-health__database" },
          h("strong", { text: "База данных" }),
          h("span", { class: data.database ? "admin-health__ok" : "admin-health__error",
            text: data.database ? "Доступна" : "Недоступна" }),
          h("span", { class: "admin-user__meta" },
            h("span", { text: "Проверено:" }), " ", adminDate(data.checked_at))),
        h("div", { class: "admin-health__providers" }, ...providers.map(([name, configured]) =>
          h("div", { class: "admin-health__provider" },
            h("strong", { text: name }),
            h("span", { class: configured ? "admin-health__ok" : "admin-health__muted",
              text: status(configured) })))));
    } catch (error) {
      health.replaceChildren(h("p", { class: "msg", role: "alert", text: error.message }));
    }
  }

  function renderAdminUsers(data) {
    adminState.total = data.total;
    adminState.page = data.page;
    const users = $("#admin-users");
    if (!data.items.length) {
      users.replaceChildren(h("tr", {}, h("td", {
        class: "admin-empty", colspan: "6", text: "Пользователи не найдены.",
      })));
    } else {
      const planTitles = { free: "Free", sprint: "Sprint", full_search: "Full Search", career_growth: "Career Growth" };
      users.replaceChildren(...data.items.map((user) =>
        h("tr", {
          class: `admin-user-row${user.id === adminState.selectedId ? " is-selected" : ""}`,
          onClick: () => loadAdminUser(user.id),
        },
          h("td", {},
            h("button", {
              class: "admin-user__open", type: "button", "data-account-id": user.id,
            },
            h("strong", { text: user.name || user.login || user.email }),
            h("span", { text: user.email }),
            h("small", { text: user.login ? `@${user.login}` : "Без логина" })),
          ),
          h("td", {}, h("span", { class: "admin-badge", text: planTitles[user.plan] || user.plan || "Free" })),
          h("td", { class: "admin-table__muted", text: user.resume_present ? `${formatNumber(user.resume_chars)} симв.` : "Нет" }),
          h("td", { class: "admin-table__muted", text: user.telegram_linked ? "Привязан" : "—" }),
          h("td", { class: "admin-table__muted", text: adminDate(user.created_at) }),
          h("td", {}, h("span", {
            class: `admin-badge ${user.blocked ? "admin-badge--blocked" : "admin-badge--active"}`,
            text: user.blocked ? "Чёрный список" : "Активен",
          })),
        )));
    }
    const pages = Math.max(1, Math.ceil(data.total / data.limit));
    $("#admin-page-label").textContent = `${t("Страница")} ${data.page} / ${pages} · ${formatNumber(data.total)} ${t("пользователей")}`;
    $("#admin-prev").disabled = data.page <= 1;
    $("#admin-next").disabled = data.page >= pages;
  }

  async function loadAdminUsers(page = 1) {
    adminState.page = page;
    const params = new URLSearchParams({
      page: String(page), limit: String(adminState.limit), status: adminState.status,
      plan: adminState.plan, sort: adminState.sort, order: adminState.order,
    });
    if (adminState.query) params.set("q", adminState.query);
    try {
      const data = await api(`/api/admin/users?${params}`);
      renderAdminUsers(data);
      showMsg($("#admin-msg"), "");
    } catch (error) {
      showMsg($("#admin-msg"), error.message);
    }
  }

  async function loadAdminAudit(page = 1) {
    adminState.auditPage = page;
    const params = new URLSearchParams({
      page: String(page), limit: "25", action: adminState.auditAction, status: adminState.auditStatus,
    });
    if (adminState.auditQuery) params.set("q", adminState.auditQuery);
    try {
      const data = await api(`/api/admin/audit?${params}`);
      $("#admin-audit").replaceChildren(...data.items.map((event) =>
        h("div", { class: "admin-audit__row" },
          h("time", { dateTime: event.created_at || "", text: adminDate(event.created_at) }),
          h("span", { class: "admin-audit__actor", text: event.actor_email }),
          h("span", { class: "admin-audit__description",
            text: `${event.action.replace(/_/g, " ")} · ${event.target_id || "—"}` }),
          h("span", { class: `admin-audit__status admin-audit__status--${event.status}`,
            text: event.status === "completed" ? "Успешно" : event.status === "failed" ? "Ошибка" : "В процессе" }),
          h("details", { class: "admin-audit__details" },
            h("summary", {}, "Детали"),
            h("pre", { text: JSON.stringify(event.details, null, 2) })))));
      if (!data.items.length) {
        $("#admin-audit").replaceChildren(h("p", { class: "muted", text: "Записей пока нет." }));
      }
      const pages = Math.max(1, Math.ceil(data.total / data.limit));
      $("#admin-audit-page-label").textContent = `${t("Страница")} ${data.page} / ${pages} · ${formatNumber(data.total)} ${t("записей")}`;
      $("#admin-audit-prev").disabled = data.page <= 1;
      $("#admin-audit-next").disabled = data.page >= pages;
    } catch (error) {
      $("#admin-audit").replaceChildren(h("p", { class: "msg", role: "alert", text: error.message }));
    }
  }

  async function loadAdminSafetyAlerts() {
    const container = $("#admin-safety-alerts");
    try {
      const data = await api("/api/admin/safety-alerts");
      const count = $("#admin-safety-count");
      if (adminState.safetyUnread !== null && data.unread > adminState.safetyUnread) {
        toast(`${t("Новых сигналов безопасности")}: ${formatNumber(data.unread - adminState.safetyUnread)}`);
      }
      adminState.safetyUnread = data.unread;
      count.hidden = data.unread < 1;
      count.textContent = data.unread > 99 ? "99+" : formatNumber(data.unread);
      count.setAttribute("aria-label", `${t("Непросмотренных сигналов")}: ${data.unread}`);
      if (!data.items.length) {
        container.replaceChildren(h("p", { class: "muted", text: "Сигналов пока нет." }));
        return;
      }
      container.replaceChildren(...data.items.map((alert) => {
        const categories = alert.categories.map((category) =>
          category.replace(/_/g, " ").replace(/\//g, " · "));
        const item = h("article", { class: "admin-safety__item" },
          h("div", { class: "admin-safety__top" },
            h("strong", { text: categories.join(", ") || "Возможный риск" }),
            h("time", { dateTime: alert.created_at || "", text: adminDate(alert.created_at) })),
          h("p", { text: alert.source === "voice" ? "Голосовая расшифровка" : "Текстовый чат" }),
          h("code", { text: `${t("Аккаунт ID:")} ${alert.account_id}` }));
        if (alert.reviewed) {
          item.append(h("span", { class: "admin-safety__reviewed", text: "Просмотрено" }));
        } else {
          const button = h("button", {
            class: "admin-page-button", type: "button",
            onClick: () => acknowledgeAdminSafetyAlert(alert.id, button),
          }, "Отметить просмотренным");
          item.append(button);
        }
        return item;
      }));
    } catch (error) {
      container.replaceChildren(h("p", { class: "msg", role: "alert", text: error.message }));
    }
  }

  async function acknowledgeAdminSafetyAlert(alertId, button) {
    button.disabled = true;
    try {
      await api(`/api/admin/safety-alerts/${encodeURIComponent(alertId)}/acknowledge`, {
        method: "POST",
      });
      await loadAdminSafetyAlerts();
    } catch (error) {
      button.disabled = false;
      toast(error.message);
    }
  }

  async function loadAdminUser(accountId) {
    const requestId = ++adminState.detailRequest;
    adminState.selectedId = accountId;
    for (const row of $("#admin-users").rows) {
      const openButton = row.querySelector(".admin-user__open");
      row.classList.toggle("is-selected", Boolean(openButton && openButton.dataset.accountId === accountId));
    }
    const details = $("#admin-user-detail");
    const panel = $("#admin-user-panel");
    details.setAttribute("aria-busy", "true");
    details.replaceChildren(h("p", { class: "muted", text: "Загружаем профиль пользователя…" }));
    $("#admin-details-title").textContent = "Карточка пользователя";
    $("#admin-user-hint").textContent = "Загружаем профиль и доступные действия…";
    $("#admin-user-close").hidden = false;
    panel.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth", block: "start" });
    try {
      const data = await api(`/api/admin/users/${encodeURIComponent(accountId)}`);
      if (requestId !== adminState.detailRequest) return;
      const account = data.account;
      $("#admin-details-title").textContent = account.name || account.login || account.email;
      $("#admin-user-hint").textContent = account.email;
      const items = [
        ["Имя", account.name],
        ["Логин", account.login || "—"],
        ["Email", account.email],
        ["ID аккаунта", account.id],
        ["Внутренний user key", account.user_key ?? "—"],
        ["Telegram ID", account.telegram_id ?? "—"],
        ["Язык интерфейса", account.language || "ru"],
        ["Создан аккаунт", adminDate(account.created_at)],
        ["Обновлён", adminDate(account.updated_at)],
        ["Пароль изменён", adminDate(account.password_changed_at)],
        ["Telegram", account.telegram_linked ? "Привязан" : "Не привязан"],
        ["Статус", account.blocked ? "В чёрном списке" : "Активен"],
        ["Тариф", `${account.plan}${account.plan_expires_at ? ` · до ${adminDate(account.plan_expires_at)}` : ""}`],
        ["Тариф начат", adminDate(account.plan_started_at)],
        ["Блокировка установлена", adminDate(account.blocked_at)],
        ["Результаты анализа", data.counts.analyses],
        ["Сообщения чата", data.counts.chat_messages],
        ["Сессии чата", data.counts.chat_sessions],
        ["Активные входы", data.counts.active_sessions],
        ["Интервью", data.counts.interviews],
        ["Пробное интервью", data.interview_trial_used ? "Использовано" : "Не использовано"],
      ];
      const filters = data.filters || {};
      const resumeSection = h("section", { class: "admin-detail__section" },
        h("h3", { text: `Резюме${data.resume_name ? ` · ${data.resume_name}` : ""}` }),
        h("pre", { class: "admin-resume", text: data.resume_text || "Резюме не добавлено." }));
      const filterSection = h("section", { class: "admin-detail__section" },
        h("h3", { text: "Фильтры поиска" }),
        h("pre", { class: "admin-resume", text: Object.keys(filters).length
          ? JSON.stringify(filters, null, 2) : "Фильтры поиска не настроены." }));
      const usageSection = h("section", { class: "admin-detail__section" },
        h("h3", { text: "Использование квот" }),
        h("p", { class: "muted", text: Object.entries(account.usage || {}).map(([feature, usage]) =>
          `${feature}: ${usage.daily_used}/${usage.daily_limit} ${usage.unit} за день · ${usage.period_used}/${usage.period_limit ?? "без лимита"} за период`).join(" · ") || "Нет данных о квотах." }));
      const resumeProfileSection = h("section", { class: "admin-detail__section" },
        h("h3", { text: "Структурированный профиль резюме" }),
        h("pre", { class: "admin-resume", text: Object.keys(data.resume_profile || {}).length
          ? JSON.stringify(data.resume_profile, null, 2) : "Профиль резюме ещё не сформирован." }));
      const chatList = h("div", { class: "admin-record-list" },
        ...(data.recent_chats.length ? data.recent_chats.map((chat) => adminChatRecord(chat))
          : [h("p", { class: "muted", text: "Сохранённых чатов нет." })]));
      let chatsMore;
      chatsMore = h("button", {
        class: "admin-page-button admin-activity-more", type: "button",
        hidden: data.recent_chats.length >= data.counts.chat_sessions,
        onClick: () => loadMoreAdminActivity(accountId, "chats", chatList, chatsMore, data.counts.chat_sessions),
      }, "Показать ещё чаты");
      const recentChatsSection = h("section", { class: "admin-detail__section" },
        h("h3", { text: `Чаты · ${formatNumber(data.counts.chat_sessions)}` }),
        chatList, chatsMore);
      const interviewList = h("div", { class: "admin-record-list" },
        ...(data.recent_interviews.length ? data.recent_interviews.map((interview) => adminInterviewRecord(interview))
          : [h("p", { class: "muted", text: "Сохранённых интервью нет." })]));
      let interviewsMore;
      interviewsMore = h("button", {
        class: "admin-page-button admin-activity-more", type: "button",
        hidden: data.recent_interviews.length >= data.counts.interviews,
        onClick: () => loadMoreAdminActivity(accountId, "interviews", interviewList, interviewsMore, data.counts.interviews),
      }, "Показать ещё интервью");
      const recentInterviewsSection = h("section", { class: "admin-detail__section" },
        h("h3", { text: `Интервью · ${formatNumber(data.counts.interviews)}` }),
        interviewList, interviewsMore);
      const nameInput = h("input", {
        type: "text", maxlength: "80", value: account.name || "", "aria-label": "Имя пользователя",
      });
      const loginInput = h("input", {
        type: "text", maxlength: "32", value: account.login || "", "aria-label": "Логин пользователя",
      });
      const emailInput = h("input", {
        type: "email", maxlength: "254", required: true, value: account.email || "",
        "aria-label": "Email пользователя",
      });
      const languageSelect = h("select", { "aria-label": "Язык пользователя" },
        ...[["ru", "Русский"], ["uz", "Узбекский"], ["kk", "Казахский"], ["ky", "Кыргызский"], ["tg", "Таджикский"], ["tk", "Туркменский"]]
          .map(([value, title]) => h("option", { value, text: title })));
      languageSelect.value = account.language || "ru";
      const profileSection = h("section", { class: "admin-detail__section" },
        h("h3", { text: "Профиль пользователя" }),
        h("div", { class: "admin-profile" },
          h("label", { class: "field" }, h("span", { text: "Имя" }), nameInput),
          h("label", { class: "field" }, h("span", { text: "Логин" }), loginInput),
          h("label", { class: "field" }, h("span", { text: "Email" }), emailInput),
          h("label", { class: "field" }, h("span", { text: "Язык" }), languageSelect),
          h("button", {
            class: "btn btn--primary", type: "button",
            onClick: () => saveAdminProfile(
              accountId, nameInput.value, loginInput.value, emailInput.value, languageSelect.value,
            ),
          }, "Сохранить профиль")));
      const passwordInput = h("input", {
        type: "password", minlength: "12", maxlength: "200", autocomplete: "new-password",
        "aria-label": "Новый пароль пользователя",
      });
      const passwordConfirmation = h("input", {
        type: "password", minlength: "12", maxlength: "200", autocomplete: "new-password",
        "aria-label": "Подтверждение нового пароля",
      });
      const passwordSection = h("section", { class: "admin-detail__section admin-password" },
        h("h3", { text: "Безопасность аккаунта" }),
        h("p", { class: "muted", text: "Существующий пароль нельзя посмотреть: хранится только необратимый scrypt-хэш. Здесь можно задать новый пароль (не менее 12 символов); после смены все активные входы пользователя завершатся." }),
        h("div", { class: "admin-profile" },
          h("label", { class: "field" }, h("span", { text: "Новый пароль" }), passwordInput),
          h("label", { class: "field" }, h("span", { text: "Повторите пароль" }), passwordConfirmation),
          h("button", {
            class: "btn btn--ghost", type: "button",
            onClick: () => resetAdminPassword(accountId, passwordInput.value, passwordConfirmation.value),
          }, "Задать новый пароль")));
      const planSelect = h("select", { id: "admin-plan" },
        ...[["free", "Без тарифа"], ["sprint", "Sprint"], ["full_search", "Полный поиск"], ["career_growth", "Карьерный рост"]]
          .map(([value, title]) => h("option", { value, text: title })));
      planSelect.value = account.plan;
      const daysInput = h("input", { id: "admin-plan-days", type: "number", min: "1", max: "365", value: "30", "aria-label": "Дней тарифа" });
      const quotaFeature = h("select", { "aria-label": "Квота для сброса" },
        ...[["all", "Все квоты"], ["chat", "Чат"], ["search", "Поиск"], ["voice", "Голос"], ["analysis", "Анализ"]]
          .map(([value, title]) => h("option", { value, text: title })));
      const actions = h("div", { class: "admin-actions" },
        h("label", { class: "field" }, h("span", { text: "Назначить тариф" }), planSelect),
        h("label", { class: "field" }, h("span", { text: "Дней" }), daysInput),
        h("button", { class: "btn btn--primary", type: "button", onClick: () => setAdminPlan(accountId) }, "Сохранить тариф"),
        h("button", {
          class: "btn btn--ghost", type: "button",
          onClick: () => setAdminBlocked(accountId, !account.blocked),
        }, account.blocked ? "Убрать из чёрного списка" : "В чёрный список"),
        h("button", {
          class: "btn btn--ghost", type: "button",
          onClick: () => resetAdminUsage(accountId, quotaFeature.value),
        }, "Сбросить квоту"),
        h("button", {
          class: "btn btn--ghost", type: "button", disabled: data.counts.active_sessions === 0,
          onClick: () => revokeAdminSessions(accountId),
        }, `Завершить сессии (${formatNumber(data.counts.active_sessions)})`),
        h("button", {
          class: "btn btn--ghost", type: "button", disabled: !account.telegram_linked,
          onClick: () => unlinkAdminTelegram(accountId),
        }, "Отвязать Telegram"),
        h("button", {
          class: "btn btn--ghost", type: "button", disabled: !account.resume_present,
          onClick: () => removeAdminResume(accountId),
        }, "Удалить резюме"),
        h("button", {
          class: "btn btn--danger", type: "button",
          onClick: () => deleteAdminAccount(accountId, account.email),
        }, "Удалить аккаунт"));
      details.replaceChildren(
        h("div", { class: "admin-detail" },
          h("div", { class: "admin-detail__grid" },
            items.map(([label, value]) => h("div", { class: "admin-detail__item" },
              h("span", { text: label }), h("strong", { text: value ?? "—" })))),
          profileSection, resumeSection, resumeProfileSection, filterSection, usageSection,
          recentChatsSection, recentInterviewsSection, passwordSection, actions));
      details.removeAttribute("aria-busy");
    } catch (error) {
      if (requestId !== adminState.detailRequest) return;
      details.removeAttribute("aria-busy");
      details.replaceChildren(h("p", { class: "msg", role: "alert", text: error.message }));
      showMsg($("#admin-msg"), error.message);
    }
  }

  function adminChatRecord(chat) {
    return h("div", { class: "admin-record" },
      h("strong", { text: chat.title }),
      h("span", { text: `Режимы: ${chat.modes.join(", ") || "—"} · Создан: ${adminDate(chat.created_at)} · Последняя активность: ${adminDate(chat.updated_at)}` }));
  }

  function adminInterviewRecord(interview) {
    return h("div", { class: "admin-record" },
      h("strong", { text: interview.target || "Собеседование" }),
      h("span", { text: `Режим: ${interview.mode || "—"} · Ответов: ${interview.turns} · Средняя оценка: ${interview.average_score ?? "—"} · Завершено: ${adminDate(interview.completed_at)}` }));
  }

  async function loadMoreAdminActivity(accountId, kind, list, button, total) {
    const offset = list.children.length;
    button.disabled = true;
    try {
      const params = new URLSearchParams({ kind, offset: String(offset), limit: "10" });
      const data = await api(`/api/admin/users/${encodeURIComponent(accountId)}/activity?${params}`);
      if (accountId !== adminState.selectedId) return;
      const render = kind === "chats" ? adminChatRecord : adminInterviewRecord;
      list.append(...data.items.map(render));
      button.hidden = offset + data.items.length >= total;
      if (data.items.length === 0 && offset < total) {
        throw new Error("Не удалось загрузить следующую страницу истории.");
      }
    } catch (error) {
      showMsg($("#admin-msg"), error.message);
    } finally {
      button.disabled = false;
    }
  }

  function closeAdminUser(message = "Выберите пользователя, чтобы открыть профиль и действия.") {
    adminState.detailRequest += 1;
    adminState.selectedId = "";
    $("#admin-user-detail").removeAttribute("aria-busy");
    $("#admin-user-detail").replaceChildren(h("p", { class: "admin-empty", text: message }));
    $("#admin-details-title").textContent = "Карточка пользователя";
    $("#admin-user-hint").textContent = "Выберите пользователя в списке выше";
    $("#admin-user-close").hidden = true;
    for (const row of $("#admin-users").rows) row.classList.remove("is-selected");
  }

  function showAdminUserError(error) {
    showMsg($("#admin-msg"), error.message);
    if (!adminState.selectedId) return;
    const details = $("#admin-user-detail");
    const previous = details.querySelector(".admin-detail__message");
    if (previous) previous.remove();
    details.prepend(h("p", { class: "msg admin-detail__message", role: "alert", text: error.message }));
  }

  async function refreshAdmin() {
    if (adminRefreshing) return;
    adminRefreshing = true;
    try {
      const [overview] = await Promise.all([
        api("/api/admin/overview"),
        loadAdminUsers(adminState.page),
        loadAdminAudit(),
        loadAdminSafetyAlerts(),
        loadAdminHealth(),
        loadAdminSiteSettings(),
      ]);
      renderAdminOverview(overview);
    } catch (error) {
      showMsg($("#admin-msg"), error.message);
    } finally {
      adminRefreshing = false;
    }
  }

  async function refreshAdminAccount(accountId, refreshOverview = false) {
    const tasks = [loadAdminUser(accountId), loadAdminAudit()];
    if (refreshOverview) {
      tasks.push(api("/api/admin/overview").then(renderAdminOverview));
    }
    await Promise.all(tasks);
  }

  async function saveAdminProfile(accountId, name, login, email, language) {
    if (!$("#admin-user-detail").querySelector('input[type="email"]').reportValidity()) return;
    try {
      await api(`/api/admin/users/${encodeURIComponent(accountId)}/profile`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, login, email, language }),
      });
      await refreshAdminAccount(accountId);
      toast("Профиль пользователя обновлён.");
    } catch (error) { showAdminUserError(error); }
  }

  async function resetAdminPassword(accountId, password, confirmation) {
    if (password !== confirmation) {
      showAdminUserError(new Error("Пароли не совпадают."));
      return;
    }
    if (!window.confirm(t("Задать новый пароль и завершить все активные сессии пользователя?"))) return;
    try {
      await api(`/api/admin/users/${encodeURIComponent(accountId)}/password`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password, confirmation }),
      });
      await refreshAdminAccount(accountId);
      toast("Пароль изменён; активные сессии завершены.");
    } catch (error) { showAdminUserError(error); }
  }

  async function removeAdminResume(accountId) {
    if (!window.confirm(t("Удалить резюме и извлечённые из него данные профиля? Пользователь сможет загрузить резюме снова."))) return;
    try {
      await api(`/api/admin/users/${encodeURIComponent(accountId)}/resume`, { method: "DELETE" });
      await refreshAdminAccount(accountId, true);
      toast("Резюме и связанные данные профиля удалены.");
    } catch (error) { showAdminUserError(error); }
  }

  async function saveAdminSiteSettings(event) {
    event.preventDefault();
    const button = $("#admin-site-settings-form").querySelector('button[type="submit"]');
    const status = $("#admin-site-settings-status");
    const announcement = $("#admin-announcement").value.trim();
    busy(button, true);
    status.textContent = "";
    status.removeAttribute("role");
    try {
      const saved = await api("/api/admin/settings", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          registration_enabled: $("#admin-registration-enabled").checked,
          announcement,
        }),
      });
      applySiteSettings(saved);
      status.textContent = "Настройки сохранены.";
      await loadAdminAudit();
    } catch (error) {
      status.textContent = error.message;
      status.setAttribute("role", "alert");
    } finally { busy(button, false); }
  }

  async function openAdmin() {
    if (!state.isAdmin) return;
    const currentView = document.body.dataset.view;
    state.adminReturnView = ["app", "onboarding"].includes(currentView) ? currentView : "app";
    setView("admin");
    setAdminAutoRefresh(Number($("#admin-auto-refresh").value));
    await refreshAdmin();
  }

  async function setAdminBlocked(accountId, blocked) {
    if (!window.confirm(t(blocked
      ? "Добавить аккаунт в чёрный список?"
      : "Убрать аккаунт из чёрного списка?"))) return;
    try {
      const result = await api(`/api/admin/users/${encodeURIComponent(accountId)}/block`, {
        method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ blocked }),
      });
      await refreshAdminAccount(accountId, true);
      toast(blocked
        ? result.notification_sent === true
          ? "Добавлен в чёрный список. Email-уведомление отправлено."
          : result.notification_sent === false
            ? "Аккаунт заблокирован, но email не отправлен. Проверьте настройки почты."
            : "Аккаунт добавлен в чёрный список."
        : "Аккаунт удалён из чёрного списка.");
    } catch (error) { showAdminUserError(error); }
  }

  async function setAdminPlan(accountId) {
    const plan = $("#admin-plan").value;
    const days = Number($("#admin-plan-days").value);
    try {
      await api(`/api/admin/users/${encodeURIComponent(accountId)}/subscription`, {
        method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ plan, days }),
      });
      await refreshAdminAccount(accountId, true);
      toast("Тариф пользователя обновлён.");
    } catch (error) { showAdminUserError(error); }
  }

  async function resetAdminUsage(accountId, feature) {
    if (!window.confirm(t(feature === "all" ? "Сбросить все квоты этого аккаунта?" : `Сбросить квоту «${feature}» этого аккаунта?`))) return;
    try {
      await api(`/api/admin/users/${encodeURIComponent(accountId)}/reset-usage`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ feature }),
      });
      await refreshAdminAccount(accountId);
      toast(feature === "all" ? "Квоты пользователя сброшены." : "Квота пользователя сброшена.");
    } catch (error) { showAdminUserError(error); }
  }

  async function revokeAdminSessions(accountId) {
    if (!window.confirm(t("Завершить все активные сессии этого пользователя?"))) return;
    try {
      const result = await api(`/api/admin/users/${encodeURIComponent(accountId)}/sessions/revoke`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
      });
      await refreshAdminAccount(accountId);
      toast(`Завершено сессий: ${formatNumber(result.revoked)}.`);
    } catch (error) { showAdminUserError(error); }
  }

  async function unlinkAdminTelegram(accountId) {
    if (!window.confirm(t("Отвязать Telegram от этого аккаунта? Пользователь сможет привязать его снова."))) return;
    try {
      await api(`/api/admin/users/${encodeURIComponent(accountId)}/telegram/unlink`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
      });
      await refreshAdminAccount(accountId);
      toast("Telegram отвязан.");
    } catch (error) { showAdminUserError(error); }
  }

  async function deleteAdminAccount(accountId, email) {
    if (!window.confirm(t("Удаление необратимо: будут удалены аккаунт и связанные пользовательские данные."))) return;
    const confirmation = window.prompt(t("Введите email аккаунта для подтверждения удаления."));
    if (confirmation === null) return;
    try {
      await api(`/api/admin/users/${encodeURIComponent(accountId)}`, {
        method: "DELETE", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm_email: confirmation.trim() }),
      });
      closeAdminUser("Аккаунт удалён.");
      toast(t(`Аккаунт ${email} удалён.`));
      await refreshAdmin();
    } catch (error) { showAdminUserError(error); }
  }

  $("#admin-nav").addEventListener("click", openAdmin);
  $("#admin-luna-form").addEventListener("submit", sendLunaMessage);
  $("#admin-back").addEventListener("click", () => setView(state.adminReturnView));
  $("#admin-user-close").addEventListener("click", () => closeAdminUser());
  $("#admin-search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    adminState.query = $("#admin-query").value.trim();
    void loadAdminUsers(1);
  });
  $("#admin-status").addEventListener("change", (event) => {
    adminState.status = event.target.value;
    void loadAdminUsers(1);
  });
  $("#admin-plan-filter").addEventListener("change", (event) => {
    adminState.plan = event.target.value;
    void loadAdminUsers(1);
  });
  $("#admin-sort").addEventListener("change", (event) => {
    adminState.sort = event.target.value;
    void loadAdminUsers(1);
  });
  $("#admin-sort-order").addEventListener("click", (event) => {
    adminState.order = adminState.order === "desc" ? "asc" : "desc";
    const descending = adminState.order === "desc";
    event.currentTarget.textContent = descending ? "↓ По убыванию" : "↑ По возрастанию";
    event.currentTarget.setAttribute("aria-label", `Порядок: по ${descending ? "убыванию" : "возрастанию"}`);
    void loadAdminUsers(1);
  });
  $("#admin-prev").addEventListener("click", () => void loadAdminUsers(adminState.page - 1));
  $("#admin-next").addEventListener("click", () => void loadAdminUsers(adminState.page + 1));
  $("#admin-audit-refresh").addEventListener("click", () => {
    adminState.auditQuery = $("#admin-audit-query").value.trim();
    adminState.auditAction = $("#admin-audit-action").value;
    adminState.auditStatus = $("#admin-audit-status").value;
    void loadAdminAudit(1);
  });
  $("#admin-audit-query").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      $("#admin-audit-refresh").click();
    }
  });
  $("#admin-audit-prev").addEventListener("click", () => void loadAdminAudit(adminState.auditPage - 1));
  $("#admin-audit-next").addEventListener("click", () => void loadAdminAudit(adminState.auditPage + 1));
  $("#admin-safety-refresh").addEventListener("click", loadAdminSafetyAlerts);
  $("#admin-health-refresh").addEventListener("click", loadAdminHealth);
  $("#admin-refresh").addEventListener("click", refreshAdmin);
  $("#admin-page-size").value = String(adminState.limit);
  $("#admin-page-size").addEventListener("change", (event) => {
    const limit = Number(event.target.value);
    if (![10, 25, 50].includes(limit)) return;
    adminState.limit = limit;
    localStorage.setItem("smartai.admin.pageSize", String(limit));
    void loadAdminUsers(1);
  });
  const savedDensity = localStorage.getItem("smartai.admin.density");
  $("#admin-density").value = savedDensity === "compact" ? "compact" : "comfortable";
  document.body.dataset.adminDensity = $("#admin-density").value;
  $("#admin-density").addEventListener("change", (event) => {
    const density = event.target.value === "compact" ? "compact" : "comfortable";
    document.body.dataset.adminDensity = density;
    localStorage.setItem("smartai.admin.density", density);
  });
  const savedRefreshInterval = Number(localStorage.getItem("smartai.admin.refreshInterval"));
  $("#admin-auto-refresh").value = [30, 60].includes(savedRefreshInterval) ? String(savedRefreshInterval) : "0";
  function setAdminAutoRefresh(seconds) {
    if (adminRefreshTimer) window.clearInterval(adminRefreshTimer);
    adminRefreshTimer = null;
    if (seconds > 0) {
      adminRefreshTimer = window.setInterval(() => {
        if (document.body.dataset.view === "admin") void refreshAdmin();
      }, seconds * 1000);
    }
  }
  setAdminAutoRefresh(Number($("#admin-auto-refresh").value));
  $("#admin-auto-refresh").addEventListener("change", (event) => {
    const seconds = [30, 60].includes(Number(event.target.value)) ? Number(event.target.value) : 0;
    localStorage.setItem("smartai.admin.refreshInterval", String(seconds));
    setAdminAutoRefresh(seconds);
  });
  for (const link of document.querySelectorAll("[data-admin-nav]")) {
    link.addEventListener("click", () => {
      document.querySelectorAll("[data-admin-nav]").forEach((item) => item.classList.toggle("is-active", item === link));
    });
  }

  function setStep(n) {
    document.body.dataset.step = String(n);
    $("#step-2").className = n === 2 ? "current" : "done";
    $("#step-3").className = n === 3 ? "current" : "";
    $("#filters-submit").textContent = "Сохранить и найти вакансии";
    window.scrollTo({ top: 0 });
  }

  function enter(p) {
    state.account = p.account;
    state.isAdmin = p.is_admin === true;
    document.body.dataset.admin = String(state.isAdmin);
    i18n.setLanguage(p.account.language || "ru");
    $("#user-name").textContent = p.account.login || p.account.name;
    $("#user-box").hidden = false;
    $("#admin-nav").hidden = !state.isAdmin;
    applyProfile(p);
    if (state.isAdmin) {
      setView("app");
      void openAdmin();
    } else if (p.onboarded) { $("#filters-submit").textContent = "Сохранить фильтры"; setView("app"); }
    else { setView("onboarding"); setStep(p.resume.has ? 3 : 2); }
  }

  function resetSession() {
    state.account = null; state.profile = null; state.keywords = [];
    state.isAdmin = false;
    lunaState.messages = [];
    lunaState.sending = false;
    $("#admin-luna-messages").replaceChildren(
      h("p", {
        class: "admin-luna__welcome",
        text: "Привет! Я Luna. Могу помочь с настройками сайта и действиями над аккаунтами. Для выполнения изменений попрошу подтверждение.",
      }),
    );
    showMsg($("#admin-luna-msg"), "");
    document.body.dataset.admin = "false";
    if (adminRefreshTimer) window.clearInterval(adminRefreshTimer);
    adminRefreshTimer = null;
    updateUsage();
    updateSearchButton();
    chatState.messages = [];
    chatState.failedMessage = null;
    chatState.sessions = [];
    chatState.sessionId = "";
    chatState.loadedSessionId = "";
    setChatSidebarOpen(false);
    chatLog.replaceChildren(); closeDialog(chatDialog);
    cards.replaceChildren();
    $("#empty").hidden = false;
    $("#progress").hidden = true;
    $("#user-box").hidden = true;
    applyTheme("light");
    updateThemeToggle();
    updateChatAvailability();
    $("#resume-text").value = "";
    showMsg($("#resume-msg"), ""); showMsg($("#filters-msg"), "");
  }

  function onSessionExpired() {
    if (document.body.dataset.view === "auth") return;
    resetSession(); setView("auth"); toast("Сессия истекла. Войдите снова.");
  }

  $("#logout").addEventListener("click", async () => {
    try { await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }); } catch { /* всё равно выходим */ }
    resetSession(); setView("auth");
  });

  /* ---------- регистрация и вход ---------- */
  let authMode = "register";
  let pendingRegisterData = null;
  const atabs = [$("#atab-register"), $("#atab-login")];
  function resetRegisterVerify() {
    pendingRegisterData = null;
    $("#auth-form").hidden = false;
    $("#register-verify-form").hidden = true;
    $("#register-code").value = "";
    showMsg($("#register-verify-msg"), "");
  }
  function setAuthMode(mode) {
    authMode = mode;
    const reg = mode === "register";
    atabs.forEach((t, i) => { t.setAttribute("aria-selected", String(reg === (i === 0))); t.tabIndex = reg === (i === 0) ? 0 : -1; });
    resetRegisterVerify();
    $("#name-field").hidden = !reg;
    $("#language-field").hidden = !reg;
    $("#login-hint").hidden = !reg;
    $("#forgot-account").hidden = reg;
    if (reg) $("#account-recovery").hidden = true;
    $("#a-pass").autocomplete = reg ? "new-password" : "current-password";
    $("#pass-hint").hidden = !reg;
    $("#auth-submit").textContent = reg ? "Создать аккаунт" : "Войти";
    showMsg($("#auth-msg"), "");
  }
  function applySiteSettings(settings) {
    siteSettings.registration_enabled = settings.registration_enabled !== false;
    siteSettings.announcement = typeof settings.announcement === "string" ? settings.announcement : "";
    const notice = $("#site-announcement");
    notice.textContent = siteSettings.announcement;
    notice.hidden = !siteSettings.announcement;
    $("#atab-register").hidden = !siteSettings.registration_enabled;
    if (!siteSettings.registration_enabled && authMode === "register") setAuthMode("login");
  }
  async function loadPublicSiteSettings() {
    try {
      applySiteSettings(await api("/api/site-settings"));
    } catch (error) {
      console.error("Could not load public site settings.", error);
    }
  }
  $("#admin-site-settings-form").addEventListener("submit", saveAdminSiteSettings);
  $("#language-register").addEventListener("change", (e) => {
    i18n.setLanguage(e.target.value);
  });
  $("#language-header").addEventListener("change", async (e) => {
    const previous = state.account?.language || "ru";
    const language = e.target.value;
    i18n.setLanguage(language);
    refreshLocalizedUI();
    if (!state.account) return;
    try {
      await api("/api/account/language", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ language }),
      });
      state.account.language = language;
    } catch (error) {
      i18n.setLanguage(previous);
      refreshLocalizedUI();
      toast(error.message);
    }
  });
  atabs.forEach((t, i) => {
    t.addEventListener("click", () => setAuthMode(i === 0 ? "register" : "login"));
    t.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") { setAuthMode(i === 0 ? "login" : "register"); atabs[1 - i].focus(); }
    });
  });

  $("#auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const msg = $("#auth-msg"), btn = $("#auth-submit");
    const login = $("#a-login").value.trim(), name = $("#a-name").value.trim();
    const email = $("#a-email").value.trim(), password = $("#a-pass").value;
    showMsg(msg, "");
    if (!login) return showMsg(msg, authMode === "register" ? "Придумайте логин." : "Введите логин.");
    if (authMode === "register" && !/^[A-Za-z0-9][A-Za-z0-9_.-]{2,31}$/.test(login)) {
      return showMsg(msg, "Логин: 3–32 символа, латинские буквы, цифры и знаки _ . -, начинается с буквы или цифры.");
    }
    if (!password) return showMsg(msg, "Введите пароль.");
    if (authMode === "register" && password.length < 8) return showMsg(msg, "Пароль должен быть не короче 8 символов.");
    if (!email) return showMsg(msg, "Введите электронную почту.");
    busy(btn, true);
    try {
      if (authMode === "register") {
        const payload = { login, name, email, password, language: $("#language-register").value };
        const result = await api("/api/auth/register/request", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        pendingRegisterData = payload;
        $("#auth-form").hidden = true;
        $("#register-verify-form").hidden = false;
        $("#register-code").value = "";
        showMsg($("#register-verify-msg"), result.message || "Код подтверждения отправлен на указанный email.", true);
        $("#register-code").focus();
      } else {
        const p = await api("/api/auth/login", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ login, email, password }),
        });
        $("#a-pass").value = "";
        enter(p);
      }
    } catch (err) { showMsg(msg, err.message); }
    finally { busy(btn, false); }
  });

  $("#register-verify-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const msg = $("#register-verify-msg"), btn = $("#register-verify-submit");
    const code = $("#register-code").value.trim();
    showMsg(msg, "");
    if (!pendingRegisterData) return resetRegisterVerify();
    if (!/^[0-9]{6}$/.test(code)) return showMsg(msg, "Введите 6-значный код из письма.");
    busy(btn, true);
    try {
      const p = await api("/api/auth/register/confirm", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: pendingRegisterData.email, code }),
      });
      $("#a-pass").value = "";
      resetRegisterVerify();
      enter(p);
    } catch (err) { showMsg(msg, err.message); }
    finally { busy(btn, false); }
  });

  $("#register-resend").addEventListener("click", async () => {
    const msg = $("#register-verify-msg"), btn = $("#register-resend");
    if (!pendingRegisterData) return resetRegisterVerify();
    showMsg(msg, "");
    busy(btn, true);
    try {
      const result = await api("/api/auth/register/request", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(pendingRegisterData),
      });
      showMsg(msg, result.message || "Новый код отправлен на email.", true);
    } catch (err) { showMsg(msg, err.message); }
    finally { busy(btn, false); }
  });

  $("#register-back").addEventListener("click", () => {
    resetRegisterVerify();
  });

  $("#forgot-account").addEventListener("click", () => {
    $("#account-recovery").hidden = false;
    $("#recovery-email").value = $("#a-email").value.trim();
    $("#recovery-complete-form").hidden = true;
    showMsg($("#recovery-msg"), "");
  });
  $("#recovery-request-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#recovery-request-submit");
    const email = $("#recovery-email").value.trim();
    showMsg($("#recovery-msg"), "");
    busy(btn, true);
    try {
      const result = await api("/api/auth/recovery/request", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email }),
      });
      $("#recovery-complete-form").hidden = false;
      showMsg($("#recovery-msg"), result.message, true);
    } catch (error) {
      showMsg($("#recovery-msg"), error.message);
    } finally {
      busy(btn, false);
    }
  });
  $("#recovery-complete-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("#recovery-complete-submit");
    const login = $("#recovery-login").value.trim();
    const password = $("#recovery-password").value;
    const confirmation = $("#recovery-confirmation").value;
    if (password !== confirmation) return showMsg($("#recovery-msg"), "Пароли не совпадают.");
    busy(btn, true);
    try {
      const result = await api("/api/auth/recovery/complete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: $("#recovery-email").value.trim(),
          code: $("#recovery-code").value.trim(),
          login,
          password,
          confirmation,
        }),
      });
      $("#recovery-code").value = "";
      $("#recovery-password").value = "";
      $("#recovery-confirmation").value = "";
      enter(result);
      toast("Логин и пароль обновлены. Вы вошли в аккаунт.");
    } catch (error) {
      showMsg($("#recovery-msg"), error.message);
    } finally {
      busy(btn, false);
    }
  });

  /* ---------- чат с ИИ (только о работе) ---------- */
  const chatDialog = $("#chat-dialog");
  const chatLog = $("#chat-log"), chatInput = $("#chat-input"), chatSend = $("#chat-send");
  i18n.setText($("#chat-active-title"), "Новый чат");
  const chatState = {
    sending: false, messages: [], sessions: [], sessionId: "", loadedSessionId: "",
    sessionFilter: "all", sidebarOpen: false, failedMessage: null,
  };
  const voiceState = {
    peer: null, events: null, microphone: null, starting: false, active: false, closing: false,
    closeTimer: null, durationTimer: null, deadlineAt: 0, durationExpired: false,
    sessionLimitMinutes: 5, captions: {}, transcript: [], mode: "chat", closeResolver: null, persistOnClose: true,
  };
  const voiceAudio = $("#chat-voice-audio");
  const interviewAudio = $("#interview-live-audio");
  let chatVoiceSave = Promise.resolve();
  let interviewVoiceStop = Promise.resolve();
  const CHAT_INTRO = "Чем могу помочь с работой и карьерой?";

  function chatScroll() { chatLog.scrollTop = chatLog.scrollHeight; }

  function buildChatCard(c) {
    const meta = [c.company, c.salary ? `💰 ${c.salary}` : ""].filter(Boolean);
    return h("article", { class: "chat-card" },
      h("h3", {}, h("a", { href: `/?vacancy=${encodeURIComponent(c.id)}`, "data-vacancy": c.id, text: c.title })),
      meta.length ? h("div", { class: "chat-card__meta" }, meta.map((m) => h("span", { text: m }))) : null,
      c.match_score != null ? h("span", { class: "chip chip--ok", text: `Совпадение с резюме: ${c.match_score}%` }) : null,
      (c.skills || []).length ? h("ul", { class: "chips" }, c.skills.map((x) => h("li", { class: "chip", text: x }))) : null);
  }

  function addChatMessage(role, text, extra = {}) {
    const cls = role === "user" ? "chat__msg chat__msg--user" : `chat__msg chat__msg--ai${extra.off ? " chat__msg--off" : ""}`;
    const bubble = h("div", { class: cls }, h("span", { text }));
    if (extra.created_at) {
      const date = new Date(extra.created_at);
      if (!Number.isNaN(date.getTime())) {
        bubble.append(h("time", {
          class: "chat__time", datetime: date.toISOString(), text: date.toLocaleString("ru-RU"),
        }));
      }
    }
    if (extra.actions?.length) {
      const actions = h("div", { class: "chat__actions" });
      for (const action of extra.actions) {
        actions.append(h("button", {
          class: "chat__action",
          type: "button",
          text: action.title,
          title: action.title,
          "aria-label": action.title,
          disabled: chatState.sending || !chatQuotaAvailable(),
          onclick: action.onClick,
        }));
      }
      bubble.append(actions);
    }
    chatLog.append(bubble);
    if (extra.notice) chatLog.append(h("div", { class: "chat__notice", text: extra.notice }));
    if ((extra.vacancies || []).length) chatLog.append(h("div", { class: "chat__cards" }, extra.vacancies.map(buildChatCard)));
    chatScroll();
  }

  function renderChatHistory(messages) {
    if (messages) {
      chatState.messages = messages.map((message) => ({
        ...message,
        mode: message.mode === "voice" ? "voice" : "text",
      }));
    }
    chatLog.replaceChildren();
    if (!chatState.messages.length) {
      chatLog.append(h("p", { class: "chat__welcome", text: CHAT_INTRO }));
    } else {
      let lastTextUser = -1;
      let lastTextAssistant = -1;
      const lastIndex = chatState.messages.length - 1;
      if (lastIndex > 0) {
        const userMessage = chatState.messages[lastIndex - 1];
        const assistantMessage = chatState.messages[lastIndex];
        if (userMessage.role === "user" && assistantMessage.role === "assistant"
            && userMessage.mode !== "voice" && assistantMessage.mode !== "voice") {
          lastTextUser = lastIndex - 1;
          lastTextAssistant = lastIndex;
        }
      }
      for (const [index, m] of chatState.messages.entries()) {
        const actions = [];
        if (index === lastTextUser) {
          actions.push({
            title: "Изменить вопрос",
            onClick: () => editLastQuestion(m.text),
          });
        }
        if (index === lastTextAssistant) {
          actions.push({
            title: "Повторить ответ",
            onClick: () => sendChat(chatState.messages[lastTextUser].text, "retry"),
          });
        }
        addChatMessage(m.role === "user" ? "user" : "ai", m.text, {
          notice: m.notice, vacancies: m.vacancies, created_at: m.created_at, actions,
        });
      }
    }
    if (chatState.failedMessage) {
      addChatMessage("ai", chatState.failedMessage.error, {
        off: true,
        actions: [{
          title: "Повторить отправку",
          onClick: () => sendChat(
            chatState.failedMessage.text,
            chatState.failedMessage.action === "send" ? "send" : chatState.failedMessage.action,
          ),
        }],
      });
    }
  }

  function chatQuotaAvailable() {
    const quota = state.profile && state.profile.usage && state.profile.usage.chat;
    return !quota || (quota.daily_remaining > 0
      && (quota.period_remaining == null || quota.period_remaining > 0));
  }

  function editLastQuestion(previousText) {
    if (chatState.sending || !chatQuotaAvailable()) return;
    const changed = window.prompt("Изменить последний вопрос", previousText);
    if (changed == null || changed.trim() === previousText.trim()) return;
    void sendChat(changed, "edit");
  }

  function sessionGroupLabel(session) {
    const updated = new Date(session.updated_at || session.created_at || "");
    if (Number.isNaN(updated.getTime())) return "Ранее";
    const day = new Date(updated.getFullYear(), updated.getMonth(), updated.getDate()).getTime();
    const today = new Date();
    const todayStart = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
    const daysAgo = Math.round((todayStart - day) / 86400000);
    return daysAgo <= 0 ? "Сегодня" : daysAgo === 1 ? "Вчера" : "Ранее";
  }

  function sessionModeLabel(session) {
    const modes = session.modes || [];
    if (modes.includes("voice") && modes.includes("text")) return "Смешанный";
    return modes.includes("voice") ? "Голосовой" : "Письменный";
  }

  function renderChatSessions() {
    const list = $("#chat-sessions");
    list.replaceChildren();
    const busy = chatState.sending || voiceState.starting || voiceState.active;
    const sessions = chatState.sessions.filter((session) => {
      const modes = session.modes?.length ? session.modes : ["text"];
      return chatState.sessionFilter === "all" || modes.includes(chatState.sessionFilter);
    });
    if (!sessions.length) {
      list.append(h("p", {
        class: "chat-session__empty",
        text: chatState.sessionFilter === "voice" ? "Голосовых чатов пока нет." : "Сохранённых чатов пока нет.",
      }));
      return;
    }

    const groups = new Map();
    for (const session of sessions) {
      const label = sessionGroupLabel(session);
      if (!groups.has(label)) groups.set(label, []);
      groups.get(label).push(session);
    }
    for (const [label, items] of groups) {
      const group = h("section", { class: "chat-session-group" },
        h("h3", { class: "chat-session-group__title", text: label }));
      for (const session of items) {
        const row = h("div", {
          class: "chat-session",
          "aria-current": String(session.id === chatState.sessionId),
        });
        const select = h("button", {
          class: "chat-session__select",
          type: "button",
          disabled: busy,
          "aria-current": String(session.id === chatState.sessionId),
          onclick: () => selectChatSession(session.id),
        },
        h("span", { class: "chat-session__head" },
          h("span", { class: "chat-session__title", text: session.title || "Новый чат" }),
          h("span", { class: "chat-session__type", text: sessionModeLabel(session) })),
        h("span", { class: "chat-session__preview", text: session.preview || "Начать диалог" }));
        const actions = h("div", { class: "chat-session__actions" },
          h("button", {
            class: "chat-session__action",
            type: "button",
            title: "Изменить название",
            "aria-label": `Изменить название: ${session.title || "Новый чат"}`,
            disabled: busy,
            text: "✎",
            onclick: () => renameChatSession(session),
          }),
          h("button", {
            class: "chat-session__action chat-session__action--delete",
            type: "button",
            title: "Удалить чат",
            "aria-label": `Удалить чат: ${session.title || "Новый чат"}`,
            disabled: busy,
            text: "×",
            onclick: () => deleteChatSession(session.id),
          }));
        row.append(select, actions);
        group.append(row);
      }
      list.append(group);
    }
  }

  function setChatSessionFilter(filter) {
    chatState.sessionFilter = filter;
    for (const button of document.querySelectorAll("[data-session-filter]")) {
      button.setAttribute("aria-pressed", String(button.dataset.sessionFilter === filter));
    }
    renderChatSessions();
  }

  function setChatSidebarOpen(open) {
    chatState.sidebarOpen = open;
    $("#chat-shell").classList.toggle("chat-shell--sidebar-open", open);
    $("#chat-sidebar-toggle").setAttribute("aria-expanded", String(open));
  }

  async function refreshChatSessions() {
    const result = await api("/api/chat/sessions");
    chatState.sessions = result.sessions;
    renderChatSessions();
  }

  async function renameChatSession(session) {
    const title = window.prompt("Название чата", session.title || "Новый чат");
    if (title == null || !title.trim() || title.trim() === session.title) return;
    try {
      const result = await api(`/api/chat/sessions/${encodeURIComponent(session.id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title }),
      });
      session.title = result.title;
      if (chatState.sessionId === session.id) $("#chat-active-title").textContent = result.title;
      renderChatSessions();
    } catch (error) {
      showMsg($("#chat-msg"), error.message);
    }
  }

  async function selectChatSession(sessionId) {
    if (sessionId === chatState.sessionId && chatState.loadedSessionId === sessionId) {
      setChatSidebarOpen(false);
      return;
    }
    await chatVoiceSave;
    chatState.failedMessage = null;
    chatState.sessionId = sessionId;
    chatState.loadedSessionId = "";
    const session = chatState.sessions.find((item) => item.id === sessionId);
    if (session?.title) $("#chat-active-title").textContent = session.title;
    else i18n.setText($("#chat-active-title"), "Чат");
    renderChatSessions();
    updateChatAvailability();
    renderChatHistory([]);
    showMsg($("#chat-msg"), "");
    try {
      const result = await api(`/api/chat?session_id=${encodeURIComponent(sessionId)}`);
      if (chatState.sessionId !== sessionId) return;
      renderChatHistory(result.messages);
      chatState.loadedSessionId = sessionId;
    } catch (error) {
      showMsg($("#chat-msg"), error.message);
    }
    setChatSidebarOpen(false);
    if (!chatInput.disabled) chatInput.focus();
  }

  async function createChatSession() {
    if (voiceState.mode === "chat" && (voiceState.starting || voiceState.active)) await stopVoiceChat();
    await chatVoiceSave;
    const result = await api("/api/chat/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    chatState.sessions.unshift(result.session);
    chatState.sessionId = result.session.id;
    chatState.loadedSessionId = result.session.id;
    chatState.messages = [];
    chatState.failedMessage = null;
    setChatSessionFilter("all");
    $("#chat-active-title").textContent = result.session.title;
    renderChatHistory([]);
    renderChatSessions();
    updateChatAvailability();
    setChatSidebarOpen(false);
    chatInput.focus();
  }

  async function loadChatWorkspace() {
    await chatVoiceSave;
    await refreshChatSessions();
    const selected = chatState.sessions.find((session) => session.id === chatState.sessionId)
      || chatState.sessions[0];
    if (selected) await selectChatSession(selected.id);
    else {
      chatState.sessionId = "";
      chatState.loadedSessionId = "";
      chatState.messages = [];
      chatState.failedMessage = null;
      i18n.setText($("#chat-active-title"), "Новый чат");
      renderChatHistory([]);
      updateChatAvailability();
    }
  }

  async function deleteCurrentChat() {
    if (!chatState.sessionId) return;
    await deleteChatSession(chatState.sessionId);
  }

  async function deleteChatSession(sessionId) {
    if (chatState.sending || voiceState.starting || voiceState.active) return;
    const session = chatState.sessions.find((item) => item.id === sessionId);
    if (!window.confirm(`Удалить чат «${session?.title || "Новый чат"}» и его историю?`)) return;
    try {
      await api(`/api/chat/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
      chatState.sessions = chatState.sessions.filter((session) => session.id !== sessionId);
      if (chatState.sessionId === sessionId) {
        chatState.sessionId = "";
        chatState.loadedSessionId = "";
        if (chatState.sessions.length) await selectChatSession(chatState.sessions[0].id);
        else {
          chatState.messages = [];
          chatState.failedMessage = null;
          i18n.setText($("#chat-active-title"), "Новый чат");
          renderChatHistory([]);
          updateChatAvailability();
        }
      }
      await refreshChatSessions();
    } catch (error) {
      showMsg($("#chat-msg"), error.message);
    }
  }

  function appendChatHistoryMessage(message, extra = {}) {
    chatState.messages.push(message);
    addChatMessage(message.role === "user" ? "user" : "ai", message.text, {
      notice: message.notice, vacancies: message.vacancies, ...extra, created_at: message.created_at,
    });
  }

  function updateChatAvailability() {
    const hasResume = !!(state.profile && state.profile.resume.has);
    const usage = state.profile && state.profile.usage;
    const chatQuota = usage && usage.chat;
    const voiceQuota = usage && usage.voice;
    const chatAvailable = !chatQuota
      || (chatQuota.daily_remaining > 0 && (chatQuota.period_remaining == null || chatQuota.period_remaining > 0));
    const voiceAvailable = !!voiceQuota
      && voiceQuota.daily_remaining >= (voiceQuota.session_limit || 5)
      && (voiceQuota.period_remaining == null || voiceQuota.period_remaining >= (voiceQuota.session_limit || 5));
    const voiceBusy = voiceState.starting || voiceState.active;
    const workspaceBusy = chatState.sending || voiceBusy;
    chatInput.disabled = chatState.sending || voiceBusy || !chatAvailable;
    chatSend.disabled = chatState.sending || voiceBusy || !chatAvailable;
    $("#chat-voice-toggle").disabled = !hasResume || !voiceAvailable
      || voiceState.starting || voiceState.closing || voiceState.mode !== "chat";
    $("#chat-new").disabled = workspaceBusy;
    $("#chat-delete").disabled = workspaceBusy || !chatState.sessionId;
    for (const button of document.querySelectorAll(".chat-session__select, .chat-session__action")) {
      button.disabled = workspaceBusy;
    }
    for (const button of document.querySelectorAll(".chat__action")) {
      button.disabled = workspaceBusy || !chatQuotaAvailable();
    }
    const voiceToggleText = voiceState.mode === "interview" ? "Идёт интервью"
      : voiceState.closing ? "Завершение…" : voiceState.active ? "Завершить голосовой чат" : "🎙 Голосовой чат";
    i18n.setText($("#chat-voice-toggle"), voiceToggleText);
    if (!voiceAvailable && voiceState.mode === "chat" && !voiceState.active) {
      i18n.setText($("#chat-voice-toggle"), "Лимит голосового эфира исчерпан");
    }
    if (!chatAvailable) chatInput.placeholder = "Лимит сообщений исчерпан; проверьте остаток в профиле";
    else chatInput.placeholder = hasResume
      ? "Напишите сообщение..."
      : "Спросите о карьере; для персональных ответов добавьте резюме";
  }

  function setVoiceStatus(text, mode = voiceState.mode) {
    const status = mode === "interview" ? $("#interview-live-status") : $("#chat-voice-status");
    status.textContent = text;
    status.hidden = !text;
  }

  function persistVoiceTranscript(mode, transcript) {
    if (!transcript.length) return Promise.resolve();
    const path = mode === "interview" ? "/api/interview/live-transcript" : "/api/chat/voice-transcript";
    if (mode === "chat") chatState.loadedSessionId = "";
    const save = api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        messages: transcript,
        ...(mode === "chat" && chatState.sessionId ? { session_id: chatState.sessionId } : {}),
      }),
    }).then(() => {
      setVoiceStatus("Текстовая расшифровка сохранена в аккаунте.", mode);
      if (mode === "chat") {
        void refreshChatSessions().catch((error) => showMsg($("#chat-msg"), error.message));
      }
    }).catch((error) => {
      const message = `Не удалось сохранить расшифровку: ${error.message}`;
      showMsg(mode === "interview" ? $("#interview-msg") : $("#chat-msg"), message);
    });
    if (mode === "chat") chatVoiceSave = save;
    return save;
  }

  function cleanupVoiceChat(message = "", options = {}) {
    const mode = voiceState.mode;
    const durationExpired = voiceState.durationExpired;
    const persist = options.persist ?? voiceState.persistOnClose;
    const interviewFinished = options.interviewFinished ?? false;
    const transcript = voiceState.transcript
      .filter((entry) => entry.text.trim())
      .map(({ role, text }) => ({ role, text: text.trim() }));
    if (mode === "chat") {
      chatState.messages.push(...transcript.map((entry) => ({ ...entry, mode: "voice" })));
    }
    const resolveClose = voiceState.closeResolver;
    voiceState.closeResolver = null;
    clearTimeout(voiceState.closeTimer);
    voiceState.closeTimer = null;
    clearInterval(voiceState.durationTimer);
    voiceState.durationTimer = null;
    voiceState.microphone?.getTracks().forEach((track) => track.stop());
    voiceState.microphone = null;
    const events = voiceState.events;
    voiceState.events = null;
    events?.close();
    voiceState.peer?.close();
    voiceState.peer = null;
    const audio = mode === "interview" ? interviewAudio : voiceAudio;
    audio.pause();
    audio.srcObject = null;
    audio.hidden = true;
    voiceState.starting = false;
    voiceState.active = false;
    voiceState.closing = false;
    voiceState.deadlineAt = 0;
    voiceState.durationExpired = false;
    voiceState.captions = {};
    voiceState.transcript = [];
    voiceState.mode = "chat";
    voiceState.persistOnClose = true;
    setVoiceStatus(durationExpired ? "Лимит одной голосовой сессии (5 минут) исчерпан. Расшифровка сохранена." : message, mode);
    if (mode === "interview") {
      $("#interview-live-panel").hidden = interviewFinished;
      $("#interview-answer-form").hidden = interviewFinished;
      $("#interview-live-start").hidden = interviewFinished;
      if (interviewFinished) i18n.setText($("#interview-question"), "Интервью завершено. Расшифровка сохранена в истории.");
      else if (message) $("#interview-answer-form").hidden = false;
    }
    updateChatAvailability();
    const persistence = persist ? persistVoiceTranscript(mode, transcript) : Promise.resolve();
    const completed = persistence.then(() => {
      resolveClose?.(transcript);
      return transcript;
    });
    if (mode === "interview") interviewVoiceStop = completed.then(() => undefined);
    if (durationExpired) {
      lastSync = 0;
      void syncFromServer();
    }
    return completed;
  }

  function appendVoiceCaption(role, event) {
    if (typeof event.delta !== "string" || !event.delta) return;
    const caption = voiceState.captions[role];
    if (!caption || (Number.isFinite(event.start_ms) && event.start_ms > caption.endMs + 2000)) {
      const element = h("div", {
        class: role === "user" ? "chat__msg chat__msg--user" : "chat__msg chat__msg--ai",
        text: "",
      });
      const log = voiceState.mode === "interview" ? $("#interview-live-log") : chatLog;
      log.append(element);
      voiceState.captions[role] = {
        element, endMs: 0, message: { role: role === "user" ? "user" : "assistant", text: "" },
      };
      voiceState.transcript.push(voiceState.captions[role].message);
    }
    const current = voiceState.captions[role];
    current.element.textContent += event.delta;
    current.message.text += event.delta;
    if (Number.isFinite(event.end_ms)) current.endMs = event.end_ms;
    const log = voiceState.mode === "interview" ? $("#interview-live-log") : chatLog;
    log.scrollTop = log.scrollHeight;
  }

  function waitForIceGathering(peer) {
    if (peer.iceGatheringState === "complete") return Promise.resolve();
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        peer.removeEventListener("icegatheringstatechange", checkState);
        reject(new Error("Не удалось подготовить WebRTC-соединение."));
      }, 10000);
      function checkState() {
        if (peer.iceGatheringState !== "complete") return;
        clearTimeout(timeout);
        peer.removeEventListener("icegatheringstatechange", checkState);
        resolve();
      }
      peer.addEventListener("icegatheringstatechange", checkState);
      checkState();
    });
  }

  function handleVoiceEvent(event) {
    if (event.type === "session.input_transcript.delta") {
      appendVoiceCaption("user", event);
    } else if (event.type === "session.output_transcript.delta") {
      appendVoiceCaption("assistant", event);
    } else if (event.type === "session.input_transcript.done") {
      voiceState.captions.user = null;
    } else if (event.type === "session.output_transcript.done") {
      voiceState.captions.assistant = null;
    } else if (event.type === "session.started") {
      clearTimeout(voiceState.closeTimer);
      voiceState.closeTimer = null;
      voiceState.starting = false;
      voiceState.active = true;
      voiceState.deadlineAt = Date.now() + voiceState.sessionLimitMinutes * 60 * 1000;
      voiceState.durationTimer = setInterval(() => {
        const remaining = Math.max(0, Math.ceil((voiceState.deadlineAt - Date.now()) / 1000));
        const minutes = Math.floor(remaining / 60);
        const seconds = remaining % 60;
        const label = voiceState.mode === "interview" ? t("Голосовое интервью") : t("Голосовой чат");
        setVoiceStatus(`${label} · ${t("осталось")} ${minutes}:${String(seconds).padStart(2, "0")}`);
        if (remaining === 0 && !voiceState.closing) {
          voiceState.durationExpired = true;
          void stopVoiceChat();
        }
      }, 1000);
      setVoiceStatus(
        voiceState.mode === "interview" ? "Интервью подключено. ИИ задаёт первый вопрос; отвечайте вслух."
          : "Голосовой чат подключён. Можно говорить.",
      );
      if (voiceState.mode === "interview") {
        $("#interview-live-panel").hidden = false;
        $("#interview-live-start").hidden = true;
        $("#interview-answer-form").hidden = true;
      }
      updateChatAvailability();
    } else if (event.type === "session.closed") {
      cleanupVoiceChat(voiceState.mode === "interview" ? "Голосовое интервью приостановлено." : "Голосовой чат завершён.");
    } else if (event.type === "error") {
      cleanupVoiceChat("Ошибка голосового соединения. Попробуйте снова.");
    }
  }

  async function startVoiceSession(mode) {
    const interview = mode === "interview";
    const msg = interview ? $("#interview-msg") : $("#chat-msg");
    showMsg(msg, "");
    const voiceQuota = state.profile && state.profile.usage && state.profile.usage.voice;
    const sessionMinutes = voiceQuota && voiceQuota.session_limit || 5;
    if (!voiceQuota || voiceQuota.daily_remaining < sessionMinutes
        || (voiceQuota.period_remaining != null && voiceQuota.period_remaining < sessionMinutes)) {
      showMsg(msg, `${t("На голосовой эфир нужно не менее")} ${sessionMinutes} ${t("свободных минут. Проверьте лимиты в профиле.")}`);
      return false;
    }
    if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) {
      showMsg(msg, "Браузер не поддерживает голосовой режим. Откройте сайт через HTTPS или localhost; можно продолжить текстом.");
      return false;
    }
    voiceState.mode = mode;
    voiceState.transcript = [];
    voiceState.captions = {};
    voiceState.persistOnClose = true;
    voiceState.starting = true;
    setVoiceStatus("Запрашиваем доступ к микрофону и подключаемся…", mode);
    updateChatAvailability();
    let peer;
    let waitingForSession = false;
    try {
      peer = new RTCPeerConnection();
      voiceState.peer = peer;
      peer.addEventListener("track", (event) => {
        const audio = interview ? interviewAudio : voiceAudio;
        audio.srcObject = event.streams[0] || new MediaStream([event.track]);
        audio.hidden = false;
        audio.play().catch(() => setVoiceStatus("Соединение готово. Нажмите play, чтобы включить звук.", mode));
      });

      const microphone = await navigator.mediaDevices.getUserMedia({ audio: true });
      voiceState.microphone = microphone;
      if (voiceState.peer !== peer) throw new Error("Запуск голосового чата отменён.");
      microphone.getAudioTracks().forEach((track) => peer.addTrack(track, microphone));

      const events = peer.createDataChannel("oai-events");
      voiceState.events = events;
      events.addEventListener("message", ({ data }) => {
        try { handleVoiceEvent(JSON.parse(data)); }
        catch { setVoiceStatus("Получено некорректное событие голосового режима.", mode); }
      });
      events.addEventListener("close", () => {
        if (voiceState.events === events && (voiceState.active || voiceState.starting)) {
          cleanupVoiceChat("Голосовое соединение закрыто.");
        }
      });
      peer.addEventListener("connectionstatechange", () => {
        if (voiceState.peer !== peer) return;
        if (peer.connectionState === "failed" || peer.connectionState === "closed") {
          cleanupVoiceChat("Голосовое соединение потеряно.");
        }
      });

      await peer.setLocalDescription(await peer.createOffer());
      await waitForIceGathering(peer);
      if (voiceState.peer !== peer) throw new Error("Запуск голосового чата отменён.");
      const sdp = peer.localDescription?.sdp;
      if (!sdp) throw new Error("Не удалось создать SDP-предложение.");
      const result = await api(interview ? "/api/interview/live-session" : "/api/chat/live-session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sdp }),
      });
      if (voiceState.peer !== peer) return;
      applyUsage(result.usage);
      voiceState.sessionLimitMinutes = result.session_limit_minutes || 5;
      await peer.setRemoteDescription({ type: "answer", sdp: result.sdp });
      waitingForSession = true;
      voiceState.closeTimer = setTimeout(
        () => cleanupVoiceChat("Голосовая модель не подключилась. Попробуйте ещё раз."),
        15000,
      );
      setVoiceStatus("Ожидаем подключения голосовой модели…", mode);
      return true;
    } catch (e) {
      cleanupVoiceChat();
      showMsg(msg, e.message || "Не удалось запустить голосовой чат.");
      return false;
    } finally {
      if (!waitingForSession) voiceState.starting = false;
      updateChatAvailability();
    }
  }

  function stopVoiceChat({ persist = true } = {}) {
    const events = voiceState.events;
    if (!voiceState.active || !events || events.readyState !== "open") {
      return cleanupVoiceChat("", { persist });
    }
    voiceState.closing = true;
    voiceState.persistOnClose = persist;
    setVoiceStatus("Завершаем голосовую сессию…");
    updateChatAvailability();
    return new Promise((resolve) => {
      voiceState.closeResolver = resolve;
      try {
        events.send(JSON.stringify({ type: "session.close" }));
        voiceState.closeTimer = setTimeout(
          () => cleanupVoiceChat("Не получено подтверждение завершения. Сохраняем расшифровку.", { persist }),
          15000,
        );
      } catch {
        cleanupVoiceChat("Не удалось корректно завершить голосовую сессию.", { persist });
      }
    });
  }

  function toggleVoiceChat() {
    if (voiceState.active) stopVoiceChat();
    else if (!voiceState.starting) startVoiceSession("chat");
  }

  async function openChat() {
    showMsg($("#chat-msg"), "");
    openDialog(chatDialog);
    updateChatAvailability();
    if (!state.profile || !state.profile.resume || !state.profile.resume.has) {
      showMsg($("#chat-msg"), "Чат доступен бесплатно и без резюме. Добавьте резюме для персональных ответов и голосового режима.", true);
    }
    try { await loadChatWorkspace(); }
    catch (error) { showMsg($("#chat-msg"), error.message); }
    if (!chatInput.disabled) chatInput.focus();
  }

  async function sendChat(text, action = "send") {
    text = (text ?? chatInput.value).trim();
    const msg = $("#chat-msg");
    showMsg(msg, "");
    if (!text || chatState.sending || voiceState.starting || voiceState.active) return;
    if (text.length > 500) return showMsg(msg, "Слишком длинное сообщение: не больше 500 символов.");
    if (!chatQuotaAvailable()) return showMsg(msg, "Лимит сообщений исчерпан. Попробуйте позже или выберите тариф.");
    chatState.sending = true;
    chatState.failedMessage = null;
    updateChatAvailability();
    const sessionId = chatState.sessionId;
    const userMessage = { role: "user", text, mode: "text", created_at: new Date().toISOString() };
    if (action === "send") appendChatHistoryMessage(userMessage);
    if (action === "send") {
      chatInput.value = "";
      chatInput.style.height = "";
    }
    const wait = h("div", { class: "chat__msg chat__msg--ai chat__msg--wait", text: "ИИ читает резюме и думает…" });
    chatLog.append(wait); chatScroll();
    try {
      const r = await api("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: text,
          action,
          ...(sessionId ? { session_id: sessionId } : {}),
        }),
      });
      applyUsage(r.usage);
      if (!chatState.sessionId) chatState.sessionId = r.session_id;
      wait.remove();
      if (action === "send") {
        appendChatHistoryMessage({
          role: "assistant", text: r.reply, mode: "text",
          notice: r.notice, vacancies: r.vacancies, created_at: new Date().toISOString(),
        }, { off: r.off_topic });
      }
      await refreshChatSessions();
      const activeSession = chatState.sessions.find((session) => session.id === chatState.sessionId);
      if (activeSession) $("#chat-active-title").textContent = activeSession.title;
      if (action !== "send" && !r.off_topic) {
        const history = await api(`/api/chat?session_id=${encodeURIComponent(chatState.sessionId)}`);
        renderChatHistory(history.messages);
        chatState.loadedSessionId = chatState.sessionId;
      }
      if (r.off_topic) toast(r.reply);
    } catch (e) {
      wait.remove();
      if (action === "send") {
        chatState.messages = chatState.messages.filter((message) => message !== userMessage);
      }
      chatState.failedMessage = { text, action, error: e.message };
      renderChatHistory();
      showMsg(msg, e.message);
      lastSync = 0;
      void syncFromServer();
      if (action === "send" && !chatInput.value) chatInput.value = text;
    } finally {
      chatState.sending = false;
      updateUsage();
      updateChatAvailability();
      if (!chatInput.disabled) chatInput.focus();
    }
  }

  $("#chat-history-nav").addEventListener("click", async () => {
    await openChat();
    setChatSidebarOpen(true);
  });
  $("#chat-open").addEventListener("click", openChat);
  for (const button of document.querySelectorAll("[data-session-filter]")) {
    button.addEventListener("click", () => setChatSessionFilter(button.dataset.sessionFilter));
  }
  $("#chat-new").addEventListener("click", async () => {
    try { await createChatSession(); }
    catch (error) { showMsg($("#chat-msg"), error.message); }
  });
  $("#chat-delete").addEventListener("click", deleteCurrentChat);
  $("#chat-sidebar-toggle").addEventListener("click", () => {
    setChatSidebarOpen(!chatState.sidebarOpen);
  });
  $("#chat-sidebar-back").addEventListener("click", () => setChatSidebarOpen(false));
  $("#chat-close").addEventListener("click", () => closeDialog(chatDialog));
  chatDialog.addEventListener("click", (e) => { if (e.target === chatDialog) closeDialog(chatDialog); });
  chatDialog.addEventListener("close", () => {
    if (voiceState.mode === "chat") stopVoiceChat();
  });
  $("#chat-voice-toggle").addEventListener("click", toggleVoiceChat);
  $("#chat-form").addEventListener("submit", (e) => { e.preventDefault(); sendChat(); });
  chatInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendChat(); }
  });
  chatInput.addEventListener("input", () => {
    chatInput.style.height = "auto";
    chatInput.style.height = `${Math.min(chatInput.scrollHeight, 120)}px`;
  });
  /* ---------- переход к вакансии без перезагрузки (список результатов остаётся) ---------- */
  function leaveVacancy() {
    const v = state.returnView && state.returnView !== "vacancy" ? state.returnView : (state.account ? "app" : "auth");
    setView(v);
  }

  document.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const link = e.target.closest("a[data-vacancy]");
    if (link) {
      e.preventDefault();
      const dlg = link.closest("dialog");
      if (dlg) closeDialog(dlg);
      history.pushState({ vacancy: link.dataset.vacancy }, "", `/?vacancy=${encodeURIComponent(link.dataset.vacancy)}`);
      showVacancy(link.dataset.vacancy);
      return;
    }
    if (e.target.closest("#vacancy-back")) {
      e.preventDefault();
      history.pushState({}, "", "/");
      leaveVacancy();
    }
  });

  window.addEventListener("popstate", () => {
    const id = new URLSearchParams(location.search).get("vacancy");
    if (id) showVacancy(id); else if (document.body.dataset.view === "vacancy") leaveVacancy();
  });

  /* ---------- синхронизация с ботом: подтягиваем свежие данные аккаунта ---------- */
  let lastSync = 0;
  let syncInFlight = false;
  async function syncFromServer() {
    const view = document.body.dataset.view;
    if (!state.account || !state.profile || state.searching || (view !== "app" && view !== "onboarding")) return;
    if (syncInFlight || Date.now() - lastSync < 3000) return;
    lastSync = Date.now();
    let p;
    syncInFlight = true;
    try { p = await api("/api/me"); } catch { return; } finally { syncInFlight = false; }
    const prev = state.profile;
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    if (same(p.resume, prev.resume) && same(p.filters, prev.filters)
        && same(p.account, prev.account) && same(p.usage, prev.usage)
        && p.trial_interview_used === prev.trial_interview_used) return;
    if (view === "onboarding" && p.onboarded) { enter(p); return; }  // настройка закончена в боте

    const filtersForm = $("#filters-submit").closest("form");
    const editing = same(state.keywords, prev.filters.keywords) === false || (filtersForm && filtersForm.contains(document.activeElement));
    state.profile = p;
    state.account = p.account;
    if (p.account.language !== i18n.language) i18n.setLanguage(p.account.language || "ru");
    if (!same(p.resume, prev.resume)) { renderResume(p.resume); $("#resume-next").disabled = !p.resume.has; updateChatAvailability(); }
    if (!same(p.filters, prev.filters) && !editing) renderFilters(p.filters, p.options);
    updateUsage();
    updateChatAvailability();
    updateSearchButton();
    updatePremium();
  }
  function refreshSubscriptionAccess() {
    if (!state.account) return;
    if (document.body.dataset.premium === "active" && !hasPaidAccess()) {
      updatePremium();
      toast("Срок тарифа закончился. Премиум-инструменты отключены.");
      lastSync = 0;
      void syncFromServer();
    } else if (hasPaidAccess()) {
      renderPremiumCountdown();
    }
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshSubscriptionAccess();
      syncFromServer();
    }
  });
  window.addEventListener("focus", syncFromServer);
  setInterval(() => { if (!document.hidden) refreshSubscriptionAccess(); }, 1000);
  setInterval(() => { if (!document.hidden) syncFromServer(); }, 60000);

  /* ---------- старт ---------- */
  void loadPublicSiteSettings();
  const initialVacancyId = new URLSearchParams(location.search).get("vacancy");
  const profileRequest = telegramWebApp?.initData
    ? api("/api/auth/telegram-webapp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ init_data: telegramWebApp.initData }),
    })
    : api("/api/me");
  profileRequest
    .then((profile) => {
      enter(profile);
      if (initialVacancyId) showVacancy(initialVacancyId);
    })
    .catch((e) => {
      if (e.status === 401) {
        setView("auth");
        if (telegramWebApp?.initData) showMsg($("#auth-msg"), e.message);
        return;
      }
      setView("auth");
      showMsg($("#auth-msg"), e.status === 409 || e.status === 503
        ? e.message : "Не удаётся связаться с сервером. Обновите страницу.");
    })
    .finally(() => {
      if (initialVacancyId && document.body.dataset.view === "auth") showVacancy(initialVacancyId);
    });
})();
