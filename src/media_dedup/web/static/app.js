(() => {
  "use strict";

  const state = {
    appVersion: "2.1",
    lang: "en",
    mode: "hub", // "hub" | "project"
    csrfToken: "",
    settings: null,
    hub: null,
    projectInfo: null,
    snap: null,
    actionHistory: [],
    historyOpen: false,

    // New project form state in Hub
    newProjectFolders: [],
    discoveryPollTimer: null,
    discoveredGroups: [],
    selectedDiscoveryFolders: new Set(),

    // Workspace triage state (persisted in .mddp ui_draft)
    activeTab: "auto_safe", // "auto_safe" | "needs_review" | "subclips" | "history"
    selectedClusterKey: null,
    selectedCandidateId: null,
    stagedIds: new Set(),
    manualOffsetDelta: 0.0,
    blinkActive: false,
    savedLeftSrc: "",
    savedLeftTime: 0,
    scanPollTimer: null,
    draftSaveTimer: null,
    suppressDraftSave: false,

    // Lifecycle & focus tracking
    heartbeatTimer: null,
    lastFocusCount: 0,
    pendingPurgeBatchId: null,
    lastScanStatus: null,
    scanStartedWallMs: 0,
  };

  const $ = (id) => document.getElementById(id);

  function i18nApi() {
    return window.MEDIADEDUP_I18N || {
      detectDefaultLang: () => "en",
      translate: (_l, k) => k,
    };
  }

  function t(key, vars) {
    return i18nApi().translate(state.lang || "en", key, vars);
  }

  function applyDomTranslations() {
    document.documentElement.lang = state.lang === "zh" ? "zh-CN" : state.lang;
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const k = el.getAttribute("data-i18n");
      if (k) el.textContent = t(k);
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      const k = el.getAttribute("data-i18n-placeholder");
      if (k) el.setAttribute("placeholder", t(k));
    });
    document.querySelectorAll(".lang-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-lang") === state.lang);
    });
  }

  async function setUiLanguage(lang, persist = true) {
    const resolved = i18nApi().detectDefaultLang(lang === "auto" ? "" : lang);
    state.lang = resolved;
    applyDomTranslations();
    if (state.mode === "hub") {
      renderHubScreen();
    } else {
      updateHeaderAndTabs();
      renderClusterRail();
      renderSubclipsView();
      renderHistoryView();
      renderHistoryDrawer();
      if (state.lastScanStatus) renderScanCockpit(state.lastScanStatus);
    }
    updateDocumentTitle(state.lastScanStatus);
    if (persist && state.appVersion !== "1.1") {
      try {
        const res = await apiPost("/api/settings", { ui_language: lang });
        if (res && res.settings) state.settings = res.settings;
      } catch (_) {}
    }
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtMB(bytes) {
    const uKB = state.lang === "ru" ? "КБ" : "KB";
    const uMB = state.lang === "ru" ? "МБ" : "MB";
    const uGB = state.lang === "ru" ? "ГБ" : "GB";
    if (!bytes || bytes <= 0) return `0 ${uMB}`;
    const mb = bytes / (1024 * 1024);
    if (mb < 1) return `${(bytes / 1024).toFixed(0)} ${uKB}`;
    return mb >= 1024 ? `${(mb / 1024).toFixed(2)} ${uGB}` : `${mb.toFixed(2)} ${uMB}`;
  }

  function fmtSec(sec) {
    const u = state.lang === "ru" ? "с" : "s";
    if (sec == null || isNaN(sec)) return `0.0${u}`;
    if (sec < 60) return `${Number(sec).toFixed(1)}${u}`;
    const m = Math.floor(sec / 60);
    const s = (sec % 60).toFixed(1).padStart(4, "0");
    return `${m}:${s}`;
  }

  function fmtHumanTimer(sec) {
    if (sec == null || isNaN(sec) || sec < 0) return t("scan_eta_calc");
    const total = Math.round(Number(sec));
    const uSec = state.lang === "ru" ? "сек" : state.lang === "zh" ? "秒" : "s";
    const uHr = state.lang === "ru" ? "ч" : state.lang === "zh" ? "小时" : "h";
    const uMin = state.lang === "ru" ? "мин" : state.lang === "zh" ? "分" : "m";
    if (total < 60) return `${total} ${uSec}`;
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}${uHr} ${String(m).padStart(2, "0")}${uMin}`;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function playCompletionChime() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      const now = ctx.currentTime;
      for (const [freq, startOff] of [
        [587.33, 0.0],
        [880.0, 0.13],
      ]) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(freq, now + startOff);
        gain.gain.setValueAtTime(0.0001, now + startOff);
        gain.gain.exponentialRampToValueAtTime(0.045, now + startOff + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + startOff + 0.22);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + startOff);
        osc.stop(now + startOff + 0.24);
      }
      setTimeout(() => ctx.close().catch(() => {}), 600);
    } catch (_) {}
  }

  function updateDocumentTitle(st = null) {
    const pName =
      state.mode === "project" && state.projectInfo && state.projectInfo.name
        ? state.projectInfo.name
        : "Media-Dedup v2.0";
    if (st && st.in_progress) {
      const pct = Math.max(1, Math.min(99, Math.round(st.overall_percent || 1)));
      if (st.paused) {
        document.title = `[⏸ Пауза ${pct}%] ${pName} — Media-Dedup`;
      } else if (st.eta_sec != null && st.eta_sec > 0) {
        document.title = `[${pct}% · ~${fmtHumanTimer(st.eta_sec)}] ${pName} — Media-Dedup`;
      } else {
        document.title = `[${pct}%] ${pName} — Media-Dedup`;
      }
      return;
    }
    document.title =
      state.mode === "project"
        ? `${pName} — Media-Dedup v2.1`
        : t("app_doc_title");
  }

  function showToast(msg, isErr = false, undoFn = null) {
    const box = $("toast-container");
    const el = document.createElement("div");
    el.className = `toast${isErr ? " err" : ""}`;
    const span = document.createElement("span");
    span.textContent = msg;
    el.appendChild(span);
    if (undoFn) {
      const btn = document.createElement("button");
      btn.className = "btn btn-xs btn-outline";
      btn.textContent = "↩ Отменить";
      btn.onclick = () => {
        el.remove();
        undoFn();
      };
      el.appendChild(btn);
    }
    box.appendChild(el);
    setTimeout(() => el.remove(), undoFn ? 8000 : 4200);
  }

  async function apiGet(path) {
    const res = await fetch(path, { credentials: "same-origin" });
    const data = await res.json();
    if (!res.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.payload = data;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  async function apiPost(path, body) {
    const csrf = state.csrfToken || (state.snap ? state.snap.csrf_token : "");
    const res = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf,
      },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json();
    if (!res.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.payload = data;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  // ======================= BOOTSTRAP & SCREEN ROUTING =======================

  function applyBootstrap(boot) {
    state.appVersion = boot.app_version || "2.1";
    if (boot.csrf_token) state.csrfToken = boot.csrf_token;
    if (boot.settings) state.settings = boot.settings;
    const prefLang = state.settings && state.settings.ui_language ? state.settings.ui_language : "auto";
    state.lang = i18nApi().detectDefaultLang(prefLang === "auto" ? "" : prefLang);
    applyDomTranslations();
    state.mode = boot.mode || "project";

    const isV1 = state.appVersion === "1.1";
    $("btn-back-hub").classList.toggle("hidden", isV1);
    $("btn-toggle-history").classList.toggle("hidden", isV1);
    $("btn-open-settings").classList.toggle("hidden", isV1);
    $("hdr-ver-pill").textContent = `v${state.appVersion}`;

    if (state.mode === "hub") {
      detachAllVideos();
      stopScanPolling();
      $("workspace-screen").classList.add("hidden");
      $("hub-screen").classList.remove("hidden");
      state.hub = boot.hub || { projects: [], drives: [] };
      renderHubScreen();
    } else {
      $("hub-screen").classList.add("hidden");
      $("workspace-screen").classList.remove("hidden");
      state.projectInfo = boot.project_info || null;
      state.actionHistory = boot.action_history || [];
      restoreDraftIntoState(boot.draft_state || {}, boot.project);
      applySnapshot(boot.project);
      renderHistoryDrawer();
    }
  }

  function restoreDraftIntoState(draft, snap) {
    state.suppressDraftSave = true;
    try {
      state.stagedIds = new Set(
        Array.isArray(draft.stagedIds) ? draft.stagedIds.map((x) => Number(x)) : []
      );
      if (
        draft.activeTab &&
        ["auto_safe", "needs_review", "subclips", "history"].includes(draft.activeTab)
      ) {
        state.activeTab = draft.activeTab;
      } else if (
        snap &&
        snap.stats.auto_safe_clusters === 0 &&
        snap.stats.needs_review_clusters > 0
      ) {
        state.activeTab = "needs_review";
      } else {
        state.activeTab = "auto_safe";
      }
      state.selectedClusterKey = draft.selectedClusterKey || null;
      state.selectedCandidateId = draft.selectedCandidateId
        ? Number(draft.selectedCandidateId)
        : null;
      $("inp-search").value = draft.searchQuery || "";
      if (draft.filterMode) $("sel-filter").value = draft.filterMode;
      if (draft.sortMode) $("sel-sort").value = draft.sortMode;
    } finally {
      state.suppressDraftSave = false;
    }
  }

  function buildCurrentDraft() {
    return {
      stagedIds: Array.from(state.stagedIds),
      activeTab: state.activeTab,
      selectedClusterKey: state.selectedClusterKey,
      selectedCandidateId: state.selectedCandidateId,
      filterMode: $("sel-filter").value,
      sortMode: $("sel-sort").value,
      searchQuery: $("inp-search").value || "",
      armed: Boolean(state.snap && state.snap.armed),
    };
  }

  function scheduleDraftSave() {
    if (state.suppressDraftSave || state.mode !== "project" || state.appVersion === "1.1") {
      return;
    }
    if (state.draftSaveTimer) clearTimeout(state.draftSaveTimer);
    state.draftSaveTimer = setTimeout(() => {
      state.draftSaveTimer = null;
      apiPost("/api/project/draft", { draft: buildCurrentDraft() }).catch(() => {});
    }, 400);
  }

  async function flushDraftNow() {
    if (state.draftSaveTimer) {
      clearTimeout(state.draftSaveTimer);
      state.draftSaveTimer = null;
    }
    if (state.mode === "project" && state.appVersion !== "1.1") {
      try {
        await apiPost("/api/project/draft", { draft: buildCurrentDraft() });
      } catch (_) {}
    }
  }

  // ======================= STARTUP HUB RENDERING =======================

  function renderHubScreen() {
    const hub = state.hub || { projects: [], drives: [] };
    if (hub.settings) state.settings = hub.settings;

    // Connected drives strip (clickable for 1-click folder addition!)
    const dStrip = $("hub-drives-strip");
    dStrip.innerHTML = "";
    for (const d of hub.drives || []) {
      const chip = document.createElement("span");
      chip.className = `drive-chip clickable${d.is_removable ? " removable" : ""}`;
      const lbl = d.label ? ` (${d.label})` : "";
      chip.textContent = t("drive_chip_text", {
        icon: d.is_removable ? "🔌" : "💽",
        root: d.root,
        lbl,
        free: fmtMB(d.free_bytes),
        total: fmtMB(d.total_bytes),
      });
      chip.title = t("drive_chip_title", { root: d.root });
      chip.onclick = () => {
        const inp = $("inp-manual-folder");
        if (inp) {
          inp.value = d.root;
          inp.focus();
          updateNewProjectButtonsState();
        }
      };
      dStrip.appendChild(chip);
    }

    // Projects list
    const pList = $("hub-projects-list");
    pList.innerHTML = "";
    const projects = hub.projects || [];
    if (projects.length === 0) {
      pList.innerHTML = `<div class="muted" style="padding:14px 0">${esc(t("hub_no_projects"))}</div>`;
    } else {
      for (const p of projects) {
        const hasOffline = p.offline_roots && p.offline_roots.length > 0;
        const card = document.createElement("div");
        card.className = `project-card${hasOffline ? " has-offline" : ""}`;

        const rootsBadges = (p.roots || [])
          .map((r) => {
            const isOff = (p.offline_roots || []).includes(r);
            return `<span class="root-badge${isOff ? " offline" : ""}">${
              isOff ? "⚠ " : "📁 "
            }${esc(r)}</span>`;
          })
          .join("");

        const qWarn =
          p.quarantined_active_count > 0
            ? `<span class="mini-tag warn">${esc(
                t("proj_in_quarantine", { n: p.quarantined_active_count })
              )}</span>`
            : "";

        card.innerHTML = `
          <div class="project-card-top">
            <span class="project-title">${esc(p.name)}</span>
            <span class="pill pill-muted"><code>.mddp</code> ${fmtMB(p.mddp_size_bytes)}</span>
          </div>
          <div class="project-roots-row">${rootsBadges}</div>
          <div class="ci-tags">
            <span class="mini-tag">${esc(t("proj_indexed", { n: p.total_indexed }))}</span>
            ${qWarn}
            <span class="mini-tag">${esc(
              t("proj_updated", { ts: (p.updated_at || "").replace("T", " ").slice(0, 19) })
            )}</span>
          </div>
        `;

        if (hasOffline) {
          const alertBox = document.createElement("div");
          alertBox.className = "offline-alert";
          alertBox.innerHTML = `<div>${esc(
            t("proj_offline_warn", { n: p.offline_roots.length })
          )}</div>`;
          for (const sug of p.suggested_rebinds || []) {
            const btnSug = document.createElement("button");
            btnSug.className = "btn btn-xs btn-primary";
            btnSug.textContent = t("proj_auto_rebind", {
              old: sug.old_root,
              new: sug.new_root,
            });
            btnSug.onclick = async () => {
              try {
                const res = await apiPost("/api/hub/projects/rebind", {
                  project_id: p.project_id,
                  old_root: sug.old_root,
                  new_root: sug.new_root,
                });
                state.hub = res.hub;
                renderHubScreen();
              } catch (e) {
                showToast(e.message, true);
              }
            };
            alertBox.appendChild(btnSug);
          }
          card.appendChild(alertBox);
        }

        const actRow = document.createElement("div");
        actRow.className = "project-actions";

        const btnOpen = document.createElement("button");
        btnOpen.className = "btn btn-sm btn-primary";
        btnOpen.textContent = t("btn_open_proj");
        btnOpen.disabled = hasOffline;
        btnOpen.onclick = async () => {
          try {
            const boot = await apiPost("/api/hub/projects/open", {
              project_id: p.project_id,
            });
            applyBootstrap(boot);
          } catch (e) {
            showToast(e.message, true);
          }
        };
        actRow.appendChild(btnOpen);

        const btnRebind = document.createElement("button");
        btnRebind.className = "btn btn-sm btn-outline";
        btnRebind.textContent = hasOffline ? t("btn_rebind_offline") : t("btn_folders");
        btnRebind.onclick = () => openRebindModal(p);
        actRow.appendChild(btnRebind);

        const btnDel = document.createElement("button");
        btnDel.className = "btn btn-sm btn-ghost";
        btnDel.textContent = t("btn_del_proj");
        btnDel.onclick = () => handleDeleteProject(p);
        actRow.appendChild(btnDel);

        card.appendChild(actRow);
        pList.appendChild(card);
      }
    }

    renderNewProjectFolders();
  }

  async function handleDeleteProject(proj) {
    if (!confirm(`Удалить файл проекта «${proj.name}» (.mddp)? Сами ваши видеофайлы на дисках затронуты не будут.`)) {
      return;
    }
    try {
      const hub = await apiPost("/api/hub/projects/delete", {
        project_id: proj.project_id,
        force: false,
      });
      state.hub = hub;
      renderHubScreen();
      showToast(`Проект «${proj.name}» удалён`);
    } catch (e) {
      if (e.payload && e.payload.code === "quarantine_not_empty") {
        const rem = e.payload.remaining;
        const forceOk = confirm(
          `Внимание! В карантине проекта «${proj.name}» всё ещё лежит ${rem} неочищенных файл(ов).\n\nРекомендуется сначала открыть проект и вернуть их либо отправить в Корзину Windows.\nНажмите ОК только если хотите принудительно удалить карточку .mddp, оставив файлы в папке карантина.`
        );
        if (forceOk) {
          try {
            const hub = await apiPost("/api/hub/projects/delete", {
              project_id: proj.project_id,
              force: true,
            });
            state.hub = hub;
            renderHubScreen();
            showToast(`Проект «${proj.name}» принудительно удалён`);
          } catch (e2) {
            showToast(e2.message, true);
          }
        }
      } else {
        showToast(e.message, true);
      }
    }
  }

  function openRebindModal(proj) {
    $("rebind-modal-title").textContent = `📁 Папки и перепривязка диска — «${proj.name}»`;
    const body = $("rebind-modal-body");
    body.innerHTML = "";

    const editableRoots = (proj.roots || []).slice();

    for (const oldRoot of proj.roots || []) {
      const isOff = (proj.offline_roots || []).includes(oldRoot);
      const box = document.createElement("div");
      box.className = "project-card";
      box.innerHTML = `
        <div><strong>${isOff ? "⚠️ Недоступна:" : "📁 Активна:"}</strong> <code>${esc(oldRoot)}</code></div>
        <div class="folder-picker-row">
          <input class="text-inp flex-1" type="text" value="${esc(oldRoot)}" placeholder="Новый путь (например F:\\Archive)">
          <button class="btn btn-xs btn-outline" data-act="browse">Проводник...</button>
          <button class="btn btn-xs btn-primary" data-act="rebind">🔄 Перепривязать путь</button>
        </div>
      `;
      const inp = box.querySelector("input");
      box.querySelector('[data-act="browse"]').onclick = async () => {
        try {
          const r = await apiPost("/api/hub/pick-folder", {
            title: `Укажите новое расположение для ${oldRoot}`,
          });
          if (r.path) inp.value = r.path;
        } catch (e) {
          showToast(e.message, true);
        }
      };
      box.querySelector('[data-act="rebind"]').onclick = async () => {
        const newRoot = inp.value.trim();
        if (!newRoot || newRoot === oldRoot) return;
        try {
          const res = await apiPost("/api/hub/projects/rebind", {
            project_id: proj.project_id,
            old_root: oldRoot,
            new_root: newRoot,
          });
          state.hub = res.hub;
          $("rebind-modal").classList.add("hidden");
          renderHubScreen();
          showToast("Путь успешно перепривязан с сохранением всех хэшей!");
        } catch (e) {
          showToast(e.message, true);
        }
      };

      if (editableRoots.length > 1) {
        const btnRemove = document.createElement("button");
        btnRemove.className = "btn btn-xs btn-outline-warn";
        btnRemove.textContent = "Отключить эту папку из проекта";
        btnRemove.onclick = async () => {
          try {
            const nextRoots = editableRoots.filter((x) => x !== oldRoot);
            const res = await apiPost("/api/hub/projects/update-roots", {
              project_id: proj.project_id,
              roots: nextRoots,
            });
            state.hub = res.hub;
            $("rebind-modal").classList.add("hidden");
            renderHubScreen();
            showToast("Список папок проекта обновлён");
          } catch (e) {
            showToast(e.message, true);
          }
        };
        box.appendChild(btnRemove);
      }

      body.appendChild(box);
    }

    // Add extra folder to existing project
    const addBox = document.createElement("div");
    addBox.className = "folder-picker-row";
    addBox.innerHTML = `
      <input id="inp-rebind-add-root" class="text-inp flex-1" type="text" placeholder="Добавить ещё одну папку в этот проект...">
      <button id="btn-rebind-browse-add" class="btn btn-sm btn-outline">Проводник</button>
      <button id="btn-rebind-do-add" class="btn btn-sm btn-secondary">+ Добавить</button>
    `;
    body.appendChild(addBox);

    addBox.querySelector("#btn-rebind-browse-add").onclick = async () => {
      const r = await apiPost("/api/hub/pick-folder", { title: "Добавить папку в проект" });
      if (r.path) addBox.querySelector("#inp-rebind-add-root").value = r.path;
    };
    addBox.querySelector("#btn-rebind-do-add").onclick = async () => {
      const val = addBox.querySelector("#inp-rebind-add-root").value.trim();
      if (!val) return;
      try {
        const res = await apiPost("/api/hub/projects/update-roots", {
          project_id: proj.project_id,
          roots: [...editableRoots, val],
        });
        state.hub = res.hub;
        $("rebind-modal").classList.add("hidden");
        renderHubScreen();
        showToast("Папка добавлена в проект");
      } catch (e) {
        showToast(e.message, true);
      }
    };

    $("rebind-modal").classList.remove("hidden");
  }

  function updateNewProjectButtonsState() {
    const manualPending = Boolean(($("inp-manual-folder")?.value || "").trim());
    const hasAny = state.newProjectFolders.length > 0 || manualPending;
    $("btn-create-project").disabled = !hasAny;
    $("btn-create-project-noscan").disabled = !hasAny;
  }

  function renderNewProjectFolders() {
    const box = $("new-project-folders");
    box.innerHTML = "";
    state.newProjectFolders.forEach((folder, idx) => {
      const row = document.createElement("div");
      row.className = "folder-chip-item";
      row.innerHTML = `<span>📁 <code>${esc(folder)}</code></span>`;
      const btn = document.createElement("button");
      btn.className = "btn btn-xs btn-ghost";
      btn.textContent = "✕";
      btn.onclick = () => {
        state.newProjectFolders.splice(idx, 1);
        renderNewProjectFolders();
      };
      row.appendChild(btn);
      box.appendChild(row);
    });
    updateNewProjectButtonsState();
  }

  function addFolderToNewProject(pathStr) {
    const clean = (pathStr || "").trim();
    if (!clean) return;
    if (!state.newProjectFolders.includes(clean)) {
      state.newProjectFolders.push(clean);
      if (!$("inp-new-project-name").value.trim()) {
        const base = clean.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || "Новый проект";
        $("inp-new-project-name").value = base;
      }
    }
    renderNewProjectFolders();
  }

  // ======================= SMART PC VIDEO DISCOVERY =======================

  function startDiscoveryPolling() {
    if (state.discoveryPollTimer) clearInterval(state.discoveryPollTimer);
    $("discovery-progress-box").classList.remove("hidden");
    $("btn-stop-discovery").classList.remove("hidden");
    $("btn-start-discovery").disabled = true;

    state.discoveryPollTimer = setInterval(async () => {
      try {
        const st = await apiGet("/api/discovery/status");
        $("discovery-progress-text").textContent = `Проверено папок: ${
          st.folders_checked
        } · Найдено видео (≥ ${
          state.settings ? state.settings.min_duration_sec : 3
        }с): ${st.videos_found}${st.current ? ` · ${st.current}` : ""}`;

        if (!st.running) {
          clearInterval(state.discoveryPollTimer);
          state.discoveryPollTimer = null;
          $("discovery-progress-box").classList.add("hidden");
          $("btn-stop-discovery").classList.add("hidden");
          $("btn-start-discovery").disabled = false;

          if (st.error) {
            showToast(`Ошибка авто-поиска: ${st.error}`, true);
            return;
          }
          state.discoveredGroups = st.groups || [];
          state.selectedDiscoveryFolders = new Set(
            state.discoveredGroups.map((g) => g.folder_path)
          );
          renderDiscoveryResults();
        }
      } catch (_) {}
    }, 600);
  }

  function renderDiscoveryResults() {
    const wrap = $("discovery-results-box");
    const list = $("discovery-groups-list");
    wrap.classList.remove("hidden");
    list.innerHTML = "";

    if (state.discoveredGroups.length === 0) {
      list.innerHTML = `<div class="muted" style="padding:10px">Подходящих папок с видео не найдено. Попробуйте уменьшить мин. длительность в Настройках или выберите папку вручную.</div>`;
      $("btn-create-from-discovery").disabled = true;
      return;
    }

    for (const g of state.discoveredGroups) {
      const lbl = document.createElement("label");
      lbl.className = "disc-group-row";
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = state.selectedDiscoveryFolders.has(g.folder_path);
      chk.onchange = () => {
        if (chk.checked) state.selectedDiscoveryFolders.add(g.folder_path);
        else state.selectedDiscoveryFolders.delete(g.folder_path);
        $("btn-create-from-discovery").disabled =
          state.selectedDiscoveryFolders.size === 0;
      };
      const info = document.createElement("div");
      info.className = "flex-1";
      const samples = (g.sample_names || []).join(", ");
      info.innerHTML = `
        <div><strong>${esc(g.folder_path)}</strong> <span class="pill pill-muted">${
        g.video_count
      } видео · ${fmtMB(g.total_bytes)}</span></div>
        <div class="muted" style="font-size:11px">Примеры: ${esc(samples)}</div>
      `;
      lbl.appendChild(chk);
      lbl.appendChild(info);
      list.appendChild(lbl);
    }
    $("btn-create-from-discovery").disabled =
      state.selectedDiscoveryFolders.size === 0;
  }

  // ======================= SETTINGS MODAL =======================

  function openSettingsModal() {
    const s = state.settings || {};
    if ($("set-language")) $("set-language").value = s.ui_language || "auto";
    $("set-sensitivity").value = s.sensitivity_preset || "balanced";
    $("set-min-duration").value = s.min_duration_sec ?? 3.0;
    $("set-min-size-kb").value = s.min_file_size_kb ?? 128;
    $("set-include-images").checked = Boolean(s.include_images);
    $("set-stage2").value = s.stage2_mode || "smart";
    $("set-workers").value = s.workers ?? 0;
    $("set-quarantine-mode").value = s.quarantine_mode || "per_volume";
    $("set-custom-quarantine-dir").value = s.custom_quarantine_dir || "";
    $("custom-quarantine-row").classList.toggle(
      "hidden",
      $("set-quarantine-mode").value !== "custom"
    );
    $("settings-modal").classList.remove("hidden");
  }

  // ======================= LIFO ACTION HISTORY DRAWER =======================

  function renderHistoryDrawer() {
    const items = state.actionHistory || [];
    const activeSteps = items.filter((h) => !h.undone);
    $("cnt-drawer-steps").textContent = String(activeSteps.length);
    $("btn-undo-last-step").disabled = activeSteps.length === 0;

    const listEl = $("history-steps-list");
    listEl.innerHTML = "";
    if (items.length === 0) {
      listEl.innerHTML = `<div class="muted" style="padding:12px">Шагов пока нет. Все отметки Auto-Safe, смены эталонов, добавления в белый список и переносы в карантин появятся здесь.</div>`;
      return;
    }

    // Show newest at top for instant LIFO access
    const rev = items.slice().reverse();
    for (const h of rev) {
      const card = document.createElement("div");
      card.className = `history-step-card${h.undone ? " undone" : ""}`;
      const ts = (h.created_at || "").replace("T", " ").slice(11, 19);
      card.innerHTML = `
        <div class="ci-top">
          <span>#${h.seq_id} · ${esc(h.summary || h.action_type)}</span>
          <span class="muted" style="font-size:10.5px">${esc(ts)}</span>
        </div>
      `;
      if (!h.undone) {
        const btn = document.createElement("button");
        btn.className = "btn btn-xs btn-outline";
        btn.textContent =
          h.seq_id === activeSteps[activeSteps.length - 1].seq_id
            ? "↩ Отменить этот шаг"
            : `↩ Отменить до шага #${h.seq_id}`;
        btn.onclick = () => performHistoryUndo(h.seq_id);
        card.appendChild(btn);
      } else {
        const tag = document.createElement("span");
        tag.className = "muted";
        tag.style.fontSize = "11px";
        tag.textContent = "Отменено";
        card.appendChild(tag);
      }
      listEl.appendChild(card);
    }
  }

  async function performHistoryUndo(targetSeqId = null) {
    try {
      detachAllVideos();
      const payload = targetSeqId != null ? { target_seq_id: targetSeqId } : {};
      const res = await apiPost("/api/history/undo", payload);
      state.actionHistory = res.action_history || [];
      if (res.draft_state && Array.isArray(res.draft_state.stagedIds)) {
        state.stagedIds = new Set(res.draft_state.stagedIds.map((x) => Number(x)));
      }
      applySnapshot(res.snapshot);
      renderHistoryDrawer();
      const notes = (res.undone || [])
        .map((u) => u.note)
        .filter(Boolean)
        .join("; ");
      showToast(
        `Откат выполнен (${(res.undone || []).length} шаг.)${notes ? `: ${notes}` : ""}`
      );
    } catch (e) {
      showToast(e.message, true);
    }
  }

  // ======================= WORKSPACE TRIAGE & PLAYERS =======================

  function detachAllVideos() {
    for (const id of ["vid-left", "vid-right"]) {
      const v = $(id);
      if (v) {
        try {
          v.pause();
          v.removeAttribute("src");
          v.removeAttribute("data-item");
          v.load();
        } catch (_) {}
      }
    }
  }

  function findMemberById(itemId) {
    if (!state.snap) return null;
    for (const cl of state.snap.clusters) {
      for (const m of cl.members) {
        if (m.item_id === itemId) return { cluster: cl, member: m };
      }
    }
    return null;
  }

  function pruneStagedSelection() {
    if (!state.snap) return;
    const validCandidates = new Set();
    for (const cl of state.snap.clusters) {
      for (const m of cl.members) {
        if (!m.is_canonical) validCandidates.add(m.item_id);
      }
    }
    for (const id of Array.from(state.stagedIds)) {
      if (!validCandidates.has(id)) state.stagedIds.delete(id);
    }
  }

  function computeSelectedBytes() {
    let total = 0;
    for (const id of state.stagedIds) {
      const found = findMemberById(id);
      if (found && !found.member.warnings.includes("hardlink_zero_space")) {
        total += found.member.size;
      }
    }
    return total;
  }

  function updateHeaderAndTabs() {
    const snap = state.snap;
    if (!snap) return;

    const pInfo = state.projectInfo;
    $("hdr-project-name").textContent = pInfo && pInfo.name ? pInfo.name : "Media-Dedup";
    const roots = snap.source_roots || [snap.source_dir];
    $("hdr-source").textContent =
      roots.length > 1 ? `${roots[0]} (+ ещё ${roots.length - 1} пап.)` : roots[0];
    $("hdr-source").title = roots.join("\n");

    const qMode = state.settings && state.settings.quarantine_mode;
    $("hdr-quarantine").textContent =
      qMode === "per_volume" && state.appVersion !== "1.1"
        ? t("quarantine_per_vol")
        : snap.quarantine_dir;

    $("kpi-live").textContent = t("kpi_files_short", { n: snap.stats.live_files });
    $("kpi-clusters").textContent = `${snap.stats.clusters_total}`;

    const selCount = state.stagedIds.size;
    const selBytes = computeSelectedBytes();
    $("kpi-selected").textContent = t("kpi_sel_fmt", {
      n: selCount,
      size: fmtMB(selBytes),
    });

    $("cnt-auto-safe").textContent = snap.stats.auto_safe_clusters;
    $("cnt-needs-review").textContent = snap.stats.needs_review_clusters;
    $("cnt-subclips").textContent = snap.stats.subclips_total;
    $("cnt-history").textContent =
      snap.stats.quarantine_batches_count + snap.stats.ignored_pairs_count;

    const armBtn = $("btn-arm");
    if (snap.strict_readonly) {
      armBtn.className = "btn btn-lock locked";
      armBtn.textContent = t("arm_strict_ro");
      armBtn.disabled = true;
    } else if (snap.armed) {
      armBtn.className = "btn btn-lock unlocked";
      armBtn.textContent = t("arm_unlocked");
      armBtn.disabled = false;
    } else {
      armBtn.className = "btn btn-lock locked";
      armBtn.textContent = t("arm_locked");
      armBtn.disabled = false;
    }

    const execBtn = $("btn-execute-quarantine");
    execBtn.textContent = t("btn_exec_quarantine", { n: selCount });
    execBtn.disabled = !snap.armed || snap.strict_readonly || selCount === 0;

    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === state.activeTab);
    });

    const isClusterTab =
      state.activeTab === "auto_safe" || state.activeTab === "needs_review";
    $("view-clusters").classList.toggle("hidden", !isClusterTab);
    $("bulk-bar").classList.toggle("hidden", !isClusterTab);
    $("btn-select-autosafe").classList.toggle(
      "hidden",
      state.activeTab !== "auto_safe"
    );
    $("view-subclips").classList.toggle("hidden", state.activeTab !== "subclips");
    $("view-history").classList.toggle("hidden", state.activeTab !== "history");
    $("history-drawer").classList.toggle("hidden", !state.historyOpen);
  }

  function getFilteredClusters() {
    if (!state.snap) return [];
    const bucket = state.activeTab;
    const q = ($("inp-search").value || "").trim().toLowerCase();
    const flt = $("sel-filter").value;
    const sort = $("sel-sort").value;

    let list = state.snap.clusters.filter((c) => c.triage_bucket === bucket);

    if (q) {
      list = list.filter((c) =>
        c.members.some(
          (m) =>
            m.name.toLowerCase().includes(q) || m.path.toLowerCase().includes(q)
        )
      );
    }
    if (flt === "selected") {
      list = list.filter((c) =>
        c.members.some((m) => state.stagedIds.has(m.item_id))
      );
    } else if (flt === "warnings") {
      list = list.filter((c) => c.warnings && c.warnings.length > 0);
    } else if (flt === "multi") {
      list = list.filter((c) => c.members.length >= 3);
    }

    list = list.slice();
    if (sort === "reclaim_desc") {
      list.sort((a, b) => b.reclaimable_bytes - a.reclaimable_bytes);
    } else if (sort === "conf_desc") {
      list.sort((a, b) => b.min_confidence - a.min_confidence);
    } else if (sort === "conf_asc") {
      list.sort((a, b) => a.min_confidence - b.min_confidence);
    } else if (sort === "count_desc") {
      list.sort((a, b) => b.members.length - a.members.length);
    }
    return list;
  }

  function warningLabel(w) {
    const map = {
      audio_loss: t("warn_audio_loss"),
      longer_duration: t("warn_longer_dur"),
      duration_trimmed: t("warn_dur_trimmed"),
      higher_resolution: t("warn_higher_res"),
      aspect_mismatch: t("warn_aspect"),
      canonical_is_trashed: t("warn_trashed"),
      hardlink_zero_space: t("warn_hardlink"),
    };
    return map[w] || w;
  }

  function localizedPhaseLabel(st) {
    if (!st) return "";
    if (st.phase === "discovering") return t("phase_discovering");
    if (st.phase === "extracting") return t("phase_extracting");
    if (st.phase === "matching") {
      if (st.subphase === "faiss") return t("phase_matching_faiss");
      if (st.subphase === "align") return t("phase_matching_align");
      if (st.subphase === "onnx") return t("phase_matching_onnx");
      return t("phase_matching");
    }
    if (st.phase === "probing") return t("phase_probing");
    if (st.phase === "clustering") return t("phase_clustering");
    if (st.phase === "error") return t("phase_error", { err: st.error || "" });
    return st.phase_label || "";
  }

  function renderClusterRail() {
    const list = getFilteredClusters();
    const container = $("cluster-list");
    container.innerHTML = "";

    if (list.length === 0) {
      state.selectedClusterKey = null;
      const emptyEl = $("arena-empty");
      const st = state.lastScanStatus || (state.snap && state.snap.scan_status);
      if (st && st.in_progress) {
        const ls = st.live_stats || {};
        const curFile = st.current_file ? `<code>${esc(st.current_file)}</code>` : "...";
        const etaTxt =
          st.eta_sec != null && st.eta_sec > 0
            ? `~${fmtHumanTimer(st.eta_sec)}`
            : t("scan_eta_calc");
        emptyEl.innerHTML = `
          <div class="scan-live-empty-card">
            <h3><span class="scan-pulse-dot"></span> ${esc(
              st.paused ? t("live_card_paused") : t("live_card_running")
            )}</h3>
            <p><strong>${esc(localizedPhaseLabel(st))}</strong> (${
          st.overall_percent != null ? st.overall_percent : 1
        }%)</p>
            <p>${esc(
              t("live_card_time", {
                elapsed: fmtHumanTimer(st.elapsed_sec || 0),
                eta: etaTxt,
                speed: st.speed_per_sec > 0 ? t("scan_speed_fmt", { v: st.speed_per_sec }) : "",
              })
            )}</p>
            <p>${esc(t("live_card_now"))}${curFile}</p>
            <p>${esc(
              t("live_card_stats", {
                done: st.done || 0,
                total: st.total || ls.discovered_files || "...",
                cached: ls.cached_hits || 0,
                corrupt: ls.corrupt_count || 0,
              })
            )}</p>
            <p class="muted" style="margin-top:10px">${esc(t("live_card_hint"))}</p>
          </div>
        `;
      } else {
        emptyEl.textContent = t("empty_no_clusters");
      }
      emptyEl.classList.remove("hidden");
      $("arena-content").classList.add("hidden");
      return;
    }

    if (
      !state.selectedClusterKey ||
      !list.some((c) => c.cluster_key === state.selectedClusterKey)
    ) {
      state.selectedClusterKey = list[0].cluster_key;
      state.selectedCandidateId = null;
    }

    for (const c of list) {
      const div = document.createElement("div");
      div.className = `cluster-item${
        c.cluster_key === state.selectedClusterKey ? " active" : ""
      }`;
      const selInCluster = c.members.filter((m) =>
        state.stagedIds.has(m.item_id)
      ).length;

      const top = document.createElement("div");
      top.className = "ci-top";
      top.innerHTML = `<span>#${c.cluster_id} · ${c.members.length} ф.</span><span>+${fmtMB(
        c.reclaimable_bytes
      )}</span>`;

      const nm = document.createElement("div");
      nm.className = "ci-name";
      nm.textContent = c.members[0].name;

      const tags = document.createElement("div");
      tags.className = "ci-tags";
      tags.innerHTML = `<span class="mini-tag">${Math.round(
        c.min_confidence * 100
      )}%</span>`;
      if (selInCluster > 0) {
        tags.innerHTML += `<span class="mini-tag sel">✓ ${selInCluster} в карантин</span>`;
      }
      for (const w of c.warnings) {
        const cls =
          w === "audio_loss" || w === "longer_duration" ? "danger" : "warn";
        tags.innerHTML += `<span class="mini-tag ${cls}">${esc(warningLabel(w))}</span>`;
      }

      div.appendChild(top);
      div.appendChild(nm);
      div.appendChild(tags);
      div.onclick = () => {
        if (state.selectedClusterKey !== c.cluster_key) {
          state.selectedClusterKey = c.cluster_key;
          state.selectedCandidateId = null;
          state.manualOffsetDelta = 0.0;
          renderClusterRail();
          scheduleDraftSave();
        }
      };
      container.appendChild(div);
    }

    renderArena();
  }

  function getActiveClusterAndPair() {
    if (!state.snap || !state.selectedClusterKey) return null;
    const cl = state.snap.clusters.find(
      (c) => c.cluster_key === state.selectedClusterKey
    );
    if (!cl || cl.members.length < 2) return null;
    const canon = cl.members[0];
    const candidates = cl.members.slice(1);
    let cand = candidates.find((m) => m.item_id === state.selectedCandidateId);
    if (!cand) {
      cand = candidates[0];
      state.selectedCandidateId = cand.item_id;
    }
    return { cluster: cl, canon, cand, candidates };
  }

  function getEffectiveRelOffset(canon, cand) {
    const base =
      (cand.offset_from_canonical_sec || 0) -
      (canon.offset_from_canonical_sec || 0);
    return base + state.manualOffsetDelta;
  }

  function buildMetaChipsHtml(m, refCanon) {
    const chips = [];
    if (m.media_type === "video") {
      if (m.has_audio) {
        chips.push(
          `<span class="m-chip good">🔊 Звук (${esc(m.audio_codec || "есть")})</span>`
        );
      } else {
        const cls = refCanon && !refCanon.is_canonical ? "warn" : "danger";
        chips.push(`<span class="m-chip ${cls}">🔇 БЕЗ ЗВУКА</span>`);
      }
      const durDiff = refCanon ? m.duration_sec - refCanon.duration_sec : 0;
      let durCls = "";
      let extra = "";
      if (refCanon && durDiff > 0.75) {
        durCls = "danger";
        extra = ` (+${durDiff.toFixed(1)}с длиннее!)`;
      } else if (refCanon && durDiff < -0.75) {
        durCls = "warn";
        extra = ` (${durDiff.toFixed(1)}с короче)`;
      }
      chips.push(
        `<span class="m-chip ${durCls}">⏱ ${fmtSec(m.duration_sec)}${extra}</span>`
      );
    } else {
      chips.push(`<span class="m-chip">🖼 Изображение</span>`);
    }

    const rawRes = `${m.width}×${m.height}`;
    const actRes = `${m.active_width}×${m.active_height}`;
    const resText =
      m.active_width &&
      (Math.abs(m.active_width - m.width) > 16 ||
        Math.abs(m.active_height - m.height) > 16)
        ? `${rawRes} (актив. ${actRes})`
        : rawRes;
    const resCls = m.warnings.includes("higher_resolution") ? "warn" : "";
    chips.push(`<span class="m-chip ${resCls}">📐 ${resText}</span>`);

    chips.push(
      `<span class="m-chip">💾 ${fmtMB(m.size)}${
        m.bitrate_kbps ? ` · ${m.bitrate_kbps} кбит/с` : ""
      }</span>`
    );
    if (m.video_codec) {
      chips.push(
        `<span class="m-chip">${esc(m.video_codec.toUpperCase())}${
          m.fps ? ` · ${m.fps} fps` : ""
        }</span>`
      );
    }
    if (m.is_trashed) {
      chips.push(`<span class="m-chip warn">🗑 .trashed</span>`);
    }
    for (const w of m.warnings) {
      if (w === "audio_loss") {
        chips.push(
          `<span class="m-chip danger">⚠️ У дубля ЕСТЬ ЗВУК, а у эталона НЕТ!</span>`
        );
      } else if (w === "hardlink_zero_space") {
        chips.push(`<span class="m-chip warn">🔗 NTFS Хардлинк (0 МБ)</span>`);
      }
    }
    return chips.join("");
  }

  function applyAudioRouting() {
    const mode = $("sel-audio-source").value;
    const vL = $("vid-left");
    const vR = $("vid-right");
    vL.muted = mode !== "left";
    vR.muted = mode !== "right";
  }

  function syncRightToLeft(forceSeek = false) {
    if (!$("chk-sync-lock").checked || state.blinkActive) return;
    const ctx = getActiveClusterAndPair();
    if (!ctx || ctx.canon.media_type !== "video" || ctx.cand.media_type !== "video")
      return;

    const vL = $("vid-left");
    const vR = $("vid-right");
    const relOff = getEffectiveRelOffset(ctx.canon, ctx.cand);
    const targetR = vL.currentTime - relOff;
    const durR =
      isFinite(vR.duration) && vR.duration > 0 ? vR.duration : ctx.cand.duration_sec;

    const oobBadge = $("right-out-of-bounds");
    if (targetR < -0.05 || (durR > 0 && targetR > durR + 0.05)) {
      oobBadge.classList.remove("hidden");
      if (!vR.paused) vR.pause();
      return;
    }

    oobBadge.classList.add("hidden");
    const clampedR = Math.max(0, Math.min(durR || targetR, targetR));
    if (forceSeek || Math.abs(vR.currentTime - clampedR) > 0.12) {
      try {
        vR.currentTime = clampedR;
      } catch (_) {}
    }
    if (!vL.paused && vR.paused) {
      vR.play().catch(() => {});
    } else if (vL.paused && !vR.paused) {
      vR.pause();
    }
  }

  function renderContactStrip(canon, cand, relOff) {
    const grid = $("sync-thumbs-grid");
    grid.innerHTML = "";

    if (canon.media_type === "image" || cand.media_type === "image") {
      const card = document.createElement("div");
      card.className = "thumb-pair";
      card.innerHTML = `
        <div class="thumb-pair-imgs">
          <img loading="lazy" src="/api/thumb/${canon.item_id}?t_ms=0&size=280" alt="L">
          <img loading="lazy" src="/api/thumb/${cand.item_id}?t_ms=0&size=280" alt="R">
        </div>
        <div class="thumb-pair-lbl">Изображения (0.0с)</div>`;
      grid.appendChild(card);
      return;
    }

    const durL = Math.max(0.5, canon.duration_sec || 5.0);
    const durR = Math.max(0.5, cand.duration_sec || 5.0);
    const ovStart = Math.max(0, relOff);
    const ovEnd = Math.min(durL, durR + relOff);
    const span = Math.max(0.4, ovEnd - ovStart);

    for (const frac of [0.2, 0.5, 0.8]) {
      const tL = Math.min(durL - 0.05, Math.max(0, ovStart + frac * span));
      const tR = Math.min(durR - 0.05, Math.max(0, tL - relOff));
      const msL = Math.round(tL * 1000);
      const msR = Math.round(tR * 1000);

      const box = document.createElement("div");
      box.className = "thumb-pair";
      box.innerHTML = `
        <div class="thumb-pair-imgs">
          <img loading="lazy" src="/api/thumb/${canon.item_id}?t_ms=${msL}&size=260" alt="Эталон">
          <img loading="lazy" src="/api/thumb/${cand.item_id}?t_ms=${msR}&size=260" alt="Кандидат">
        </div>
        <div class="thumb-pair-lbl">Эталон ${fmtSec(tL)} ↔ Кандидат ${fmtSec(tR)}</div>
      `;
      box.onclick = () => {
        const vL = $("vid-left");
        const vR = $("vid-right");
        vL.pause();
        vR.pause();
        vL.currentTime = tL;
        vR.currentTime = tR;
      };
      grid.appendChild(box);
    }
  }

  function updateCandidateSelectionStyles() {
    const ctx = getActiveClusterAndPair();
    if (!ctx) return;
    const isMarked = state.stagedIds.has(ctx.cand.item_id);
    const rightCard = $("right-card");
    const roleBadge = $("right-role-badge");
    const btnQ = $("btn-toggle-quarantine");

    rightCard.classList.toggle("marked-quarantine", isMarked);
    if (isMarked) {
      roleBadge.className = "role-badge quarantine";
      roleBadge.textContent = t("badge_marked_q");
      btnQ.className = "btn btn-decision-quarantine active";
      btnQ.textContent = t("btn_unmark_q");
    } else {
      roleBadge.className = "role-badge candidate";
      roleBadge.textContent = t("badge_candidate");
      btnQ.className = "btn btn-decision-quarantine";
      btnQ.textContent = t("btn_mark_q");
    }
  }

  function renderArena() {
    const ctx = getActiveClusterAndPair();
    if (!ctx) {
      $("arena-empty").classList.remove("hidden");
      $("arena-content").classList.add("hidden");
      return;
    }
    $("arena-empty").classList.add("hidden");
    $("arena-content").classList.remove("hidden");

    const { cluster, canon, cand, candidates } = ctx;
    $("ar-cluster-title").textContent = t("cluster_title_fmt", {
      id: cluster.cluster_id,
      n: cluster.members.length,
    });
    const bPill = $("ar-bucket-pill");
    if (cluster.triage_bucket === "auto_safe") {
      bPill.className = "pill pill-safe";
      bPill.textContent = t("tab_autosafe");
    } else {
      bPill.className = "pill pill-review";
      bPill.textContent = t("tab_review");
    }
    $("ar-conf-pill").textContent = `conf: ${(
      cand.direct_confidence || cluster.min_confidence
    ).toFixed(3)}`;

    const pillsEl = $("member-pills");
    pillsEl.innerHTML = "";

    const canonPill = document.createElement("div");
    canonPill.className = "member-pill is-canon";
    canonPill.textContent = t("canon_pill_fmt", {
      name: canon.name,
      size: fmtMB(canon.size),
    });
    pillsEl.appendChild(canonPill);

    candidates.forEach((m, idx) => {
      const p = document.createElement("div");
      p.className = `member-pill${m.item_id === cand.item_id ? " active-cand" : ""}`;
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = state.stagedIds.has(m.item_id);
      chk.onclick = (ev) => {
        ev.stopPropagation();
        toggleStageItem(m.item_id);
      };
      const lbl = document.createElement("span");
      lbl.textContent = `[${idx + 1}] ${m.name} (${fmtMB(m.size)})`;
      p.appendChild(chk);
      p.appendChild(lbl);
      p.onclick = () => {
        state.selectedCandidateId = m.item_id;
        state.manualOffsetDelta = 0.0;
        renderArena();
        scheduleDraftSave();
      };
      pillsEl.appendChild(p);
    });

    $("left-name").textContent = canon.name;
    $("left-name").title = canon.path;
    $("left-path").textContent = canon.path;
    $("left-badges").innerHTML = buildMetaChipsHtml(canon, null);

    $("right-name").textContent = cand.name;
    $("right-name").title = cand.path;
    $("right-path").textContent = cand.path;
    $("right-badges").innerHTML = buildMetaChipsHtml(cand, canon);

    const relOff = getEffectiveRelOffset(canon, cand);
    $("lbl-offset").textContent = `${relOff >= 0 ? "+" : ""}${relOff.toFixed(2)}с`;

    const vL = $("vid-left");
    const vR = $("vid-right");
    const iL = $("img-left");
    const iR = $("img-right");
    $("right-out-of-bounds").classList.add("hidden");

    if (canon.media_type === "image") {
      vL.pause();
      vL.removeAttribute("src");
      vL.classList.add("hidden");
      iL.src = `/api/thumb/${canon.item_id}?t_ms=0&size=720`;
      iL.classList.remove("hidden");
    } else {
      iL.classList.add("hidden");
      vL.classList.remove("hidden");
      const wantL = `/api/stream/${canon.item_id}`;
      if (vL.getAttribute("data-item") !== String(canon.item_id)) {
        vL.setAttribute("data-item", String(canon.item_id));
        vL.src = wantL;
      }
      vL.onerror = () => {
        vL.classList.add("hidden");
        iL.src = `/api/thumb/${canon.item_id}?t_ms=1000&size=720`;
        iL.classList.remove("hidden");
      };
    }

    if (cand.media_type === "image") {
      vR.pause();
      vR.removeAttribute("src");
      vR.classList.add("hidden");
      iR.src = `/api/thumb/${cand.item_id}?t_ms=0&size=720`;
      iR.classList.remove("hidden");
    } else {
      iR.classList.add("hidden");
      vR.classList.remove("hidden");
      const wantR = `/api/stream/${cand.item_id}`;
      if (vR.getAttribute("data-item") !== String(cand.item_id)) {
        vR.setAttribute("data-item", String(cand.item_id));
        vR.src = wantR;
      }
      vR.onerror = () => {
        vR.classList.add("hidden");
        iR.src = `/api/thumb/${cand.item_id}?t_ms=1000&size=720`;
        iR.classList.remove("hidden");
      };
    }

    $("sync-controls").classList.toggle(
      "hidden",
      canon.media_type === "image" && cand.media_type === "image"
    );

    applyAudioRouting();
    updateCandidateSelectionStyles();
    renderContactStrip(canon, cand, relOff);
  }

  function toggleStageItem(itemId) {
    if (state.stagedIds.has(itemId)) {
      state.stagedIds.delete(itemId);
    } else {
      state.stagedIds.add(itemId);
    }
    updateHeaderAndTabs();
    renderClusterRail();
    updateCandidateSelectionStyles();
    scheduleDraftSave();
  }

  function renderSubclipsView() {
    const box = $("subclips-list");
    box.innerHTML = "";
    if (!state.snap || state.snap.subclips.length === 0) {
      box.innerHTML = `<div class="empty-state">Фрагментов внутри компиляций не обнаружено.</div>`;
      return;
    }

    for (const sc of state.snap.subclips) {
      const longDur = Math.max(1, sc.long_item.duration_sec);
      const leftPct = Math.min(95, (sc.position_in_long_sec / longDur) * 100);
      const widthPct = Math.max(
        3,
        Math.min(100 - leftPct, (sc.short_item.duration_sec / longDur) * 100)
      );
      const longMs = Math.round(sc.position_in_long_sec * 1000 + 500);

      const card = document.createElement("div");
      card.className = "subclip-card";
      card.innerHTML = `
        <div class="ci-top">
          <span><strong>Фрагмент #${sc.subclip_id}</strong> · уверенность ${(
        sc.final_confidence * 100
      ).toFixed(1)}% · позиция в длинном видео: <strong>${fmtSec(
        sc.position_in_long_sec
      )}</strong> из ${fmtSec(sc.long_item.duration_sec)}</span>
          <button class="btn btn-xs btn-outline-warn" data-ig-a="${
            sc.long_item.item_id
          }" data-ig-b="${sc.short_item.item_id}">🚫 Скрыть пару (Белый список)</button>
        </div>
        <div class="timeline-track" title="Положение короткого клипа внутри длинного видео">
          <div class="timeline-segment" style="left:${leftPct}%;width:${widthPct}%"></div>
        </div>
        <div class="subclip-grid">
          <div>
            <div><strong>Длинное видео (Компиляция):</strong> ${esc(
              sc.long_item.name
            )} (${fmtSec(sc.long_item.duration_sec)}, ${fmtMB(sc.long_item.size)})</div>
            <img loading="lazy" style="margin-top:6px;max-height:140px;border-radius:5px" src="/api/thumb/${
              sc.long_item.item_id
            }?t_ms=${longMs}&size=360">
            <div class="path-code" style="margin-top:4px">${esc(sc.long_item.path)}</div>
          </div>
          <div>
            <div><strong>Короткий фрагмент:</strong> ${esc(
              sc.short_item.name
            )} (${fmtSec(sc.short_item.duration_sec)}, ${fmtMB(sc.short_item.size)})</div>
            <img loading="lazy" style="margin-top:6px;max-height:140px;border-radius:5px" src="/api/thumb/${
              sc.short_item.item_id
            }?t_ms=500&size=360">
            <div class="path-code" style="margin-top:4px">${esc(sc.short_item.path)}</div>
          </div>
        </div>
      `;
      card.querySelector("button[data-ig-a]").onclick = async () => {
        try {
          const res = await apiPost("/api/whitelist/ignore-pair", {
            item_a_id: sc.long_item.item_id,
            item_b_id: sc.short_item.item_id,
          });
          if (res.action_history) state.actionHistory = res.action_history;
          applySnapshot(res.snapshot);
          renderHistoryDrawer();
          showToast("Пара скрыта в Белый список");
        } catch (e) {
          showToast(e.message, true);
        }
      };
      box.appendChild(card);
    }
  }

  function renderHistoryView() {
    const qBox = $("quarantine-batches-list");
    const wBox = $("whitelist-list");
    qBox.innerHTML = "";
    wBox.innerHTML = "";
    if (!state.snap) return;

    if (state.snap.quarantine_batches.length === 0) {
      qBox.innerHTML = `<div class="muted">Партий карантина пока нет.</div>`;
    } else {
      for (const b of state.snap.quarantine_batches) {
        const items = b.items || [];
        const movedItems = items.filter((x) => x.status === "moved");
        const movedNow = movedItems.length;

        const card = document.createElement("div");
        card.className = "batch-card";
        card.innerHTML = `
          <div class="ci-top">
            <span><strong>${esc(b.batch_id)}</strong> · статус: <code>${esc(b.status)}</code></span>
            <span>${b.files_count} ф. (${fmtMB(b.total_bytes)})</span>
          </div>
          <div class="muted" style="font-size:11.5px;margin:4px 0">Папка: <code>${esc(
            b.quarantine_dir
          )}</code></div>
        `;

        if (items.length > 0) {
          const listDiv = document.createElement("div");
          listDiv.className = "batch-items-list";
          for (const it of items) {
            const row = document.createElement("label");
            row.className = "batch-item-row";
            const baseName = String(it.orig_path || "").split(/[\\/]/).pop();
            const canCheck = it.status === "moved";
            row.innerHTML = `
              <span style="display:flex;align-items:center;gap:6px;min-width:0">
                ${
                  canCheck
                    ? `<input type="checkbox" class="chk-batch-item" data-iid="${it.item_id}" checked>`
                    : ""
                }
                <span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${esc(
                  it.orig_path
                )}">${esc(baseName)}</span>
              </span>
              <span class="mini-tag">${esc(it.status)} · ${fmtMB(it.size)}</span>
            `;
            listDiv.appendChild(row);
          }
          card.appendChild(listDiv);
        }

        if (movedNow > 0) {
          const actRow = document.createElement("div");
          actRow.className = "batch-actions-row";

          const btnRestoreSel = document.createElement("button");
          btnRestoreSel.className = "btn btn-sm btn-outline";
          btnRestoreSel.textContent = `↩ Вернуть выбранные`;
          btnRestoreSel.onclick = async () => {
            const checkedIds = Array.from(
              card.querySelectorAll(".chk-batch-item:checked")
            ).map((el) => Number(el.getAttribute("data-iid")));
            if (checkedIds.length === 0) {
              showToast("Отметьте хотя бы один файл для возврата", true);
              return;
            }
            try {
              detachAllVideos();
              const res = await apiPost("/api/quarantine/restore", {
                batch_id: b.batch_id,
                item_ids: checkedIds,
              });
              applySnapshot(res.snapshot);
              showToast(`Возвращено на исходные места: ${res.result.restored_count} ф.`);
            } catch (e) {
              showToast(e.message, true);
            }
          };
          actRow.appendChild(btnRestoreSel);

          const btnRecycle = document.createElement("button");
          btnRecycle.className = "btn btn-sm btn-secondary";
          btnRecycle.textContent = `🗑 Отправить партию в Корзину Windows (${movedNow})`;
          btnRecycle.onclick = async () => {
            if (
              !confirm(
                `Отправить ${movedNow} файл(ов) из карантина в системную Корзину Windows?\nЭталоны в исходных папках останутся на месте.`
              )
            ) {
              return;
            }
            try {
              detachAllVideos();
              const res = await apiPost("/api/quarantine/recycle", {
                batch_id: b.batch_id,
              });
              applySnapshot(res.snapshot);
              showToast(
                `Отправлено в Корзину Windows: ${res.result.recycled_count} ф.`
              );
            } catch (e) {
              showToast(e.message, true);
            }
          };
          actRow.appendChild(btnRecycle);

          const btnPurge = document.createElement("button");
          btnPurge.className = "btn btn-sm btn-outline-warn";
          btnPurge.textContent = `🔥 Удалить навсегда`;
          btnPurge.onclick = () => openPurgeModal(b, movedNow);
          actRow.appendChild(btnPurge);

          card.appendChild(actRow);
        }
        qBox.appendChild(card);
      }
    }

    const groups = new Map();
    for (const row of state.snap.ignored_pairs) {
      if (!groups.has(row.group_id)) groups.set(row.group_id, []);
      groups.get(row.group_id).push(row);
    }

    if (groups.size === 0) {
      wBox.innerHTML = `<div class="muted">Белый список пуст.</div>`;
    } else {
      for (const [gid, rows] of groups.entries()) {
        const card = document.createElement("div");
        card.className = "batch-card";
        const sample = rows[0];
        const nameA = sample.path_a.split(/[\\/]/).pop();
        const nameB = sample.path_b.split(/[\\/]/).pop();
        card.innerHTML = `
          <div class="ci-top">
            <span><strong>${esc(nameA)}</strong> ↔ ${esc(nameB)}${
          rows.length > 1 ? ` (+${rows.length - 1} связей)` : ""
        }</span>
          </div>
          <div class="muted" style="font-size:11px;margin:4px 0">${esc(
            sample.created_at
          )}</div>
        `;
        const btn = document.createElement("button");
        btn.className = "btn btn-xs btn-outline";
        btn.textContent = "↩ Вернуть в анализ";
        btn.onclick = async () => {
          try {
            const snap = await apiPost("/api/whitelist/unignore", {
              group_id: gid,
            });
            applySnapshot(snap);
            showToast("Запись удалена из Белого списка");
          } catch (e) {
            showToast(e.message, true);
          }
        };
        card.appendChild(btn);
        wBox.appendChild(card);
      }
    }
  }

  function openPurgeModal(batch, movedCount) {
    state.pendingPurgeBatchId = batch.batch_id;
    $("purge-modal-summary").innerHTML = `Партия <code>${esc(
      batch.batch_id
    )}</code>: будет окончательно удалено <strong>${movedCount} файл(ов)</strong> из папки карантина.`;
    $("chk-purge-confirm").checked = false;
    $("btn-purge-confirm").disabled = true;
    $("purge-modal").classList.remove("hidden");
  }

  function renderScanCockpit(st) {
    if (!st) return;
    state.lastScanStatus = st;
    const banner = $("scan-banner");
    const errBanner = $("scan-error-banner");

    if (st.phase === "error" && st.error) {
      errBanner.classList.remove("hidden");
      $("scan-error-text").textContent = `⚠ Ошибка сканирования: ${st.error}`;
    }

    if (!st.in_progress) {
      banner.classList.add("hidden");
      banner.classList.remove("paused");
      $("btn-scan").classList.remove("hidden");
      if ($("btn-reset-cache")) $("btn-reset-cache").classList.toggle("hidden", state.appVersion === "1.1");
      updateDocumentTitle(null);
      return;
    }

    banner.classList.remove("hidden");
    banner.classList.toggle("paused", Boolean(st.paused));
    $("btn-scan").classList.add("hidden");
    if ($("btn-reset-cache")) $("btn-reset-cache").classList.add("hidden");

    const pct =
      st.overall_percent != null
        ? Math.max(1, Math.min(99.5, Number(st.overall_percent)))
        : st.total > 0
        ? Math.min(99, Math.round((st.done / st.total) * 100))
        : 5;
    $("scan-bar-fill").style.width = `${pct}%`;

    const label = localizedPhaseLabel(st) || `Scan (${st.phase})`;
    const countPart =
      st.total > 0
        ? t("scan_count_of", { done: st.done, total: st.total, pct: pct.toFixed(1) })
        : ` (${pct.toFixed(0)}%)`;
    $("scan-banner-text").textContent = `${st.paused ? t("scan_paused_prefix") : ""}${label}${countPart}`;

    const elapsedStr = fmtHumanTimer(st.elapsed_sec || 0);
    const etaStr =
      st.paused
        ? t("scan_eta_paused")
        : st.eta_sec != null && st.eta_sec >= 0
        ? `~${fmtHumanTimer(st.eta_sec)}`
        : t("scan_eta_calc");
    const speedStr = st.speed_per_sec > 0 ? t("scan_speed_fmt", { v: st.speed_per_sec }) : "";
    const workersStr = st.active_workers ? t("scan_workers_fmt", { n: st.active_workers }) : "";
    $("scan-eta-line").textContent = t("scan_eta_fmt", {
      elapsed: elapsedStr,
      eta: etaStr,
      speed: speedStr,
      workers: workersStr,
    });

    const ls = st.live_stats || {};
    const curPart = st.current_file ? t("scan_cur_fmt", { file: st.current_file }) : "";
    $("scan-submeta-line").textContent = t("scan_submeta_fmt", {
      cur: curPart,
      newly: ls.newly_hashed || st.done || 0,
      cached: ls.cached_hits || 0,
      corrupt: ls.corrupt_count || 0,
      clusters:
        (state.snap && state.snap.stats && state.snap.stats.clusters_total) || ls.prelim_clusters || 0,
    });

    const pauseBtn = $("btn-pause-scan");
    if (pauseBtn) {
      pauseBtn.textContent = st.paused ? t("btn_resume") : t("btn_pause");
    }
    const quietBtn = $("btn-quiet-scan");
    if (quietBtn) {
      quietBtn.textContent = st.quiet_mode ? t("btn_quiet_off") : t("btn_quiet_on");
    }

    updateDocumentTitle(st);

    // Keep the live empty-screen radar ticking every second before first cluster arrives
    if (!$("arena-empty").classList.contains("hidden")) {
      renderClusterRail();
    }
  }

  function applyLiveSnapshotDuringScan(snap) {
    if (!snap) return;
    const vL = $("vid-left");
    const userWatchingVideo = vL && vL.getAttribute("src") && !vL.paused;
    state.snap = snap;
    pruneStagedSelection();
    updateHeaderAndTabs();
    if (!userWatchingVideo) {
      renderClusterRail();
      renderSubclipsView();
    }
  }

  function applySnapshot(snap) {
    state.snap = snap;
    if (snap && snap.csrf_token && !state.csrfToken) {
      state.csrfToken = snap.csrf_token;
    }
    if ($("btn-reset-cache")) {
      $("btn-reset-cache").classList.toggle("hidden", state.appVersion === "1.1");
    }
    pruneStagedSelection();
    updateHeaderAndTabs();
    renderClusterRail();
    renderSubclipsView();
    renderHistoryView();
    if (snap && snap.scan_status && snap.scan_status.in_progress) {
      renderScanCockpit(snap.scan_status);
      startScanPolling();
    } else {
      if (snap && snap.scan_status) renderScanCockpit(snap.scan_status);
      updateDocumentTitle(null);
    }
  }

  function stopScanPolling() {
    if (state.scanPollTimer) {
      clearInterval(state.scanPollTimer);
      state.scanPollTimer = null;
    }
    state.lastScanStatus = null;
    $("scan-banner").classList.add("hidden");
    $("scan-banner").classList.remove("paused");
    $("btn-scan").classList.remove("hidden");
    if ($("btn-reset-cache")) {
      $("btn-reset-cache").classList.toggle("hidden", state.appVersion === "1.1");
    }
    updateDocumentTitle(null);
  }

  function startScanPolling() {
    if (state.scanPollTimer) return;
    if (!state.scanStartedWallMs) state.scanStartedWallMs = Date.now();
    $("scan-banner").classList.remove("hidden");
    $("btn-scan").classList.add("hidden");
    if ($("btn-reset-cache")) $("btn-reset-cache").classList.add("hidden");
    $("scan-error-banner").classList.add("hidden");

    const tick = async () => {
      try {
        const st = await apiGet("/api/scan/status");
        if (st.in_progress) {
          renderScanCockpit(st);
          // Refresh live preliminary clusters automatically whenever backend publishes a new batch!
          if (
            st.snapshot_version &&
            state.snap &&
            st.snapshot_version !== state.snap.snapshot_version
          ) {
            if (state.appVersion === "1.1") {
              const snap = await apiGet("/api/bootstrap");
              applyLiveSnapshotDuringScan(snap);
            } else {
              const boot = await apiGet("/api/app/bootstrap");
              if (boot && boot.project) applyLiveSnapshotDuringScan(boot.project);
            }
          }
        } else {
          const ranMs = Date.now() - (state.scanStartedWallMs || Date.now());
          state.scanStartedWallMs = 0;
          stopScanPolling();
          if (st.phase === "error" && st.error) {
            renderScanCockpit(st);
            showToast(`Ошибка сканирования: ${st.error}`, true);
            return;
          }
          if (state.appVersion === "1.1") {
            const snap = await apiGet("/api/bootstrap");
            applySnapshot(snap);
          } else {
            const boot = await apiGet("/api/app/bootstrap");
            applyBootstrap(boot);
          }
          const foundClusters =
            (state.snap && state.snap.stats && state.snap.stats.clusters_total) || 0;
          if (ranMs > 4000) playCompletionChime();
          document.title = `[✓ Готово: ${foundClusters} класт.] ${
            (state.projectInfo && state.projectInfo.name) || "Media-Dedup"
          }`;
          showToast(
            st.cancelled
              ? `Скан остановлен: все проверенные хэши сохранены (найдено кластеров: ${foundClusters})`
              : `Готово! Найдено кластеров дубликатов: ${foundClusters}`
          );
        }
      } catch (_) {}
    };

    tick();
    state.scanPollTimer = setInterval(tick, 850);
  }

  function openQuarantineModal() {
    const ids = Array.from(state.stagedIds);
    if (ids.length === 0 || !state.snap) return;

    detachAllVideos();

    const riskyLines = [];
    for (const iid of ids) {
      const found = findMemberById(iid);
      if (!found) continue;
      const { member } = found;
      const serious = member.warnings.filter((w) =>
        ["audio_loss", "longer_duration", "higher_resolution"].includes(w)
      );
      if (serious.length > 0) {
        riskyLines.push(
          `${member.name}: ${serious.map(warningLabel).join(", ")}`
        );
      }
    }

    $("modal-summary").innerHTML = `
      <p>Выбрано к перемещению в карантин: <strong>${ids.length} файлов (${fmtMB(
      computeSelectedBytes()
    )})</strong>.</p>
      <p>Размещение карантина: <code>${esc($("hdr-quarantine").textContent)}</code></p>
      <p class="muted">В каждом затронутом кластере гарантированно остаётся минимум 1 проверенный Эталон на диске. Операцию можно откатить в 1 клик в шторке «🕘 История» или во вкладке «Карантин».</p>
    `;

    const warnBox = $("modal-warnings-box");
    const warnList = $("modal-warnings-list");
    const chkForce = $("chk-force-override");
    const btnConfirm = $("btn-modal-confirm");
    chkForce.checked = false;

    if (riskyLines.length > 0) {
      warnBox.classList.remove("hidden");
      warnList.innerHTML = riskyLines
        .slice(0, 12)
        .map((s) => `<li>${esc(s)}</li>`)
        .join("");
      btnConfirm.disabled = true;
      chkForce.onchange = () => {
        btnConfirm.disabled = !chkForce.checked;
      };
    } else {
      warnBox.classList.add("hidden");
      btnConfirm.disabled = false;
    }

    $("modal-backdrop").classList.remove("hidden");
  }

  function stepCluster(delta) {
    const list = getFilteredClusters();
    if (list.length === 0) return;
    const idx = list.findIndex((c) => c.cluster_key === state.selectedClusterKey);
    const nextIdx = Math.max(0, Math.min(list.length - 1, idx + delta));
    if (list[nextIdx].cluster_key !== state.selectedClusterKey) {
      state.selectedClusterKey = list[nextIdx].cluster_key;
      state.selectedCandidateId = null;
      state.manualOffsetDelta = 0.0;
      renderClusterRail();
      scheduleDraftSave();
    }
  }

  function setBlinkOverlay(active) {
    const ctx = getActiveClusterAndPair();
    if (!ctx) return;
    const vL = $("vid-left");
    const vR = $("vid-right");
    const badge = $("blink-badge");

    if (active && !state.blinkActive) {
      if (ctx.canon.media_type === "video" && ctx.cand.media_type === "video") {
        state.blinkActive = true;
        vL.pause();
        vR.pause();
        state.savedLeftSrc = vL.src;
        state.savedLeftTime = vL.currentTime;
        const targetR = Math.max(
          0,
          vL.currentTime - getEffectiveRelOffset(ctx.canon, ctx.cand)
        );
        badge.classList.remove("hidden");
        vL.src = vR.src;
        vL.currentTime = targetR;
      } else if (ctx.canon.media_type === "image") {
        state.blinkActive = true;
        badge.classList.remove("hidden");
        $("img-left").src = `/api/thumb/${ctx.cand.item_id}?t_ms=0&size=720`;
      }
    } else if (!active && state.blinkActive) {
      state.blinkActive = false;
      badge.classList.add("hidden");
      if (ctx.canon.media_type === "video" && state.savedLeftSrc) {
        vL.src = state.savedLeftSrc;
        vL.currentTime = state.savedLeftTime;
      } else if (ctx.canon.media_type === "image") {
        $("img-left").src = `/api/thumb/${ctx.canon.item_id}?t_ms=0&size=720`;
      }
    }
  }

  // ======================= HEARTBEAT & WINDOW CLOSE LIFECYCLE =======================

  function startHeartbeatLoop() {
    if (state.heartbeatTimer || state.appVersion === "1.1") return;
    state.heartbeatTimer = setInterval(async () => {
      try {
        const res = await apiPost("/api/app/heartbeat", {});
        if (res.focus_requests > state.lastFocusCount) {
          state.lastFocusCount = res.focus_requests;
          try {
            window.focus();
          } catch (_) {}
        }
      } catch (_) {}
    }, 2500);
  }

  // ======================= EVENT BINDINGS =======================

  function bindEvents() {
    // Hub controls
    $("btn-refresh-hub").onclick = async () => {
      try {
        state.hub = await apiGet("/api/hub/state");
        renderHubScreen();
      } catch (e) {
        showToast(e.message, true);
      }
    };

    $("btn-hub-settings").onclick = () => openSettingsModal();
    $("btn-open-settings").onclick = () => openSettingsModal();

    $("btn-add-folder-dialog").onclick = async () => {
      try {
        const res = await apiPost("/api/hub/pick-folder", {
          title: "Выберите папку с видео или медиафайлами",
        });
        if (res.path) addFolderToNewProject(res.path);
      } catch (e) {
        showToast(e.message, true);
      }
    };

    $("btn-add-manual-folder").onclick = () => {
      addFolderToNewProject($("inp-manual-folder").value);
      $("inp-manual-folder").value = "";
      updateNewProjectButtonsState();
    };
    $("inp-manual-folder").addEventListener("input", () => {
      const typed = $("inp-manual-folder").value.trim();
      if (typed && !$("inp-new-project-name").value.trim() && state.newProjectFolders.length === 0) {
        const base = typed.replace(/[\\/]+$/, "").split(/[\\/]/).pop();
        if (base && !base.endsWith(":")) {
          $("inp-new-project-name").placeholder = `Например: ${base}`;
        }
      }
      updateNewProjectButtonsState();
    });
    $("inp-manual-folder").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        $("btn-add-manual-folder").click();
      }
    });

    async function createNewProjectFromForm(startScan) {
      const pendingTyped = ($("inp-manual-folder").value || "").trim();
      if (pendingTyped) {
        addFolderToNewProject(pendingTyped);
        $("inp-manual-folder").value = "";
      }
      if (state.newProjectFolders.length === 0) return;
      const name =
        $("inp-new-project-name").value.trim() ||
        state.newProjectFolders[0].replace(/[\\/]+$/, "").split(/[\\/]/).pop() ||
        "Новый проект";
      try {
        if (startScan) state.scanStartedWallMs = Date.now();
        const boot = await apiPost("/api/hub/projects/create", {
          name,
          roots: state.newProjectFolders.slice(),
          start_scan: startScan,
        });
        state.newProjectFolders = [];
        $("inp-new-project-name").value = "";
        applyBootstrap(boot);
        if (startScan) startScanPolling();
      } catch (e) {
        showToast(e.message, true);
      }
    }

    $("btn-create-project").onclick = () => createNewProjectFromForm(true);
    $("btn-create-project-noscan").onclick = () => createNewProjectFromForm(false);

    // Smart Discovery
    $("btn-start-discovery").onclick = async () => {
      try {
        await apiPost("/api/discovery/start", {});
        startDiscoveryPolling();
      } catch (e) {
        showToast(e.message, true);
      }
    };
    $("btn-stop-discovery").onclick = async () => {
      try {
        await apiPost("/api/discovery/stop", {});
      } catch (_) {}
    };
    $("btn-disc-select-all").onclick = () => {
      state.selectedDiscoveryFolders = new Set(
        state.discoveredGroups.map((g) => g.folder_path)
      );
      renderDiscoveryResults();
    };
    $("btn-disc-select-none").onclick = () => {
      state.selectedDiscoveryFolders.clear();
      renderDiscoveryResults();
    };
    $("btn-create-from-discovery").onclick = async () => {
      const roots = Array.from(state.selectedDiscoveryFolders);
      if (roots.length === 0) return;
      const excluded = state.discoveredGroups
        .map((g) => g.folder_path)
        .filter((p) => !state.selectedDiscoveryFolders.has(p));
      const name = $("inp-discovery-project-name").value.trim() || "Видео на ПК";
      try {
        state.scanStartedWallMs = Date.now();
        const boot = await apiPost("/api/hub/projects/create", {
          name,
          roots,
          excluded_paths: excluded,
          start_scan: true,
        });
        applyBootstrap(boot);
        startScanPolling();
      } catch (e) {
        showToast(e.message, true);
      }
    };

    // Return to Hub
    $("btn-back-hub").onclick = async () => {
      try {
        detachAllVideos();
        await flushDraftNow();
        const boot = await apiPost("/api/hub/projects/close", {});
        applyBootstrap(boot);
      } catch (e) {
        showToast(e.message, true);
      }
    };

    // History Drawer
    $("btn-toggle-history").onclick = () => {
      state.historyOpen = !state.historyOpen;
      $("history-drawer").classList.toggle("hidden", !state.historyOpen);
    };
    $("btn-close-history").onclick = () => {
      state.historyOpen = false;
      $("history-drawer").classList.add("hidden");
    };
    $("btn-undo-last-step").onclick = () => performHistoryUndo(null);

    // Settings Modal
    $("set-quarantine-mode").onchange = () => {
      $("custom-quarantine-row").classList.toggle(
        "hidden",
        $("set-quarantine-mode").value !== "custom"
      );
    };
    $("btn-pick-quarantine-dir").onclick = async () => {
      try {
        const r = await apiPost("/api/hub/pick-folder", {
          title: "Выберите папку для карантина",
        });
        if (r.path) $("set-custom-quarantine-dir").value = r.path;
      } catch (e) {
        showToast(e.message, true);
      }
    };
    $("btn-settings-cancel").onclick = () =>
      $("settings-modal").classList.add("hidden");
    $("btn-settings-save").onclick = async () => {
      try {
        const chosenLang = $("set-language") ? $("set-language").value : "auto";
        const patch = {
          ui_language: chosenLang,
          sensitivity_preset: $("set-sensitivity").value,
          min_duration_sec: parseFloat($("set-min-duration").value) || 0,
          min_file_size_kb: parseInt($("set-min-size-kb").value, 10) || 0,
          include_images: $("set-include-images").checked,
          stage2_mode: $("set-stage2").value,
          workers: parseInt($("set-workers").value, 10) || 0,
          quarantine_mode: $("set-quarantine-mode").value,
          custom_quarantine_dir: $("set-custom-quarantine-dir").value.trim(),
        };
        const res = await apiPost("/api/settings", patch);
        state.settings = res.settings;
        await setUiLanguage(chosenLang, false);
        $("settings-modal").classList.add("hidden");
        updateHeaderAndTabs();
        showToast(t("toast_saved_settings"));
      } catch (e) {
        showToast(e.message, true);
      }
    };

    document.querySelectorAll(".lang-btn").forEach((btn) => {
      btn.onclick = () => {
        const l = btn.getAttribute("data-lang");
        if (l) setUiLanguage(l, true);
      };
    });

    // Rebind Modal close
    $("btn-rebind-cancel").onclick = () =>
      $("rebind-modal").classList.add("hidden");

    // Purge Modal
    $("chk-purge-confirm").onchange = () => {
      $("btn-purge-confirm").disabled = !$("chk-purge-confirm").checked;
    };
    $("btn-purge-cancel").onclick = () => {
      state.pendingPurgeBatchId = null;
      $("purge-modal").classList.add("hidden");
    };
    $("btn-purge-confirm").onclick = async () => {
      if (!state.pendingPurgeBatchId || !$("chk-purge-confirm").checked) return;
      const bid = state.pendingPurgeBatchId;
      $("btn-purge-confirm").disabled = true;
      try {
        const res = await apiPost("/api/quarantine/purge", {
          batch_id: bid,
          confirmed: true,
        });
        $("purge-modal").classList.add("hidden");
        state.pendingPurgeBatchId = null;
        applySnapshot(res.snapshot);
        showToast(`Безвозвратно удалено из карантина: ${res.result.purged_count} ф.`);
      } catch (e) {
        $("purge-modal").classList.add("hidden");
        showToast(e.message, true);
      }
    };

    // Workspace Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.onclick = () => {
        state.activeTab = btn.dataset.tab;
        state.selectedClusterKey = null;
        updateHeaderAndTabs();
        renderClusterRail();
        scheduleDraftSave();
      };
    });

    $("inp-search").oninput = () => {
      renderClusterRail();
      scheduleDraftSave();
    };
    $("sel-filter").onchange = () => {
      renderClusterRail();
      scheduleDraftSave();
    };
    $("sel-sort").onchange = () => {
      renderClusterRail();
      scheduleDraftSave();
    };

    $("btn-prev-cluster").onclick = () => stepCluster(-1);
    $("btn-next-cluster").onclick = () => stepCluster(1);

    // Arm lock
    $("btn-arm").onclick = async () => {
      if (!state.snap) return;
      try {
        const res = await apiPost("/api/arm", { armed: !state.snap.armed });
        state.snap.armed = res.armed;
        updateHeaderAndTabs();
        scheduleDraftSave();
        showToast(
          res.armed
            ? "🔓 Режим карантина разблокирован"
            : "🔒 Включён безопасный режим Только просмотр"
        );
      } catch (e) {
        showToast(e.message, true);
      }
    };

    // Scan, Pause, Quiet Throttle, Stop, & Reset Cache
    $("btn-scan").onclick = async () => {
      try {
        const workers =
          state.settings && state.settings.workers > 0
            ? state.settings.workers
            : 8;
        state.scanStartedWallMs = Date.now();
        const st = await apiPost("/api/scan/start", { workers });
        renderScanCockpit(st);
        startScanPolling();
      } catch (e) {
        showToast(e.message, true);
      }
    };
    if ($("btn-pause-scan")) {
      $("btn-pause-scan").onclick = async () => {
        try {
          const curPaused = Boolean(state.lastScanStatus && state.lastScanStatus.paused);
          const st = await apiPost("/api/scan/pause", { paused: !curPaused });
          renderScanCockpit(st);
          showToast(
            st.paused
              ? "⏸ Скан на паузе (уже посчитанные хэши сохранены)"
              : "▶ Сканирование продолжено"
          );
        } catch (e) {
          showToast(e.message, true);
        }
      };
    }
    if ($("btn-quiet-scan")) {
      $("btn-quiet-scan").onclick = async () => {
        try {
          const curQuiet = Boolean(state.lastScanStatus && state.lastScanStatus.quiet_mode);
          const st = await apiPost("/api/scan/throttle", { quiet: !curQuiet });
          renderScanCockpit(st);
          showToast(
            st.quiet_mode
              ? "🌙 Включён Тихий режим (2 потока — ПК не будет тормозить)"
              : `⚡ Полная скорость (${st.active_workers} поток.)`
          );
        } catch (e) {
          showToast(e.message, true);
        }
      };
    }
    $("btn-stop-scan").onclick = async () => {
      try {
        await apiPost("/api/scan/stop", {});
        showToast("Завершаем текущий файл и показываем уже найденные дубликаты...");
      } catch (e) {
        showToast(e.message, true);
      }
    };
    if ($("btn-reset-cache")) {
      $("btn-reset-cache").onclick = async () => {
        if (
          !confirm(
            "Очистить кэш хэшей этого проекта и пересканировать все файлы с 0%?\n\nВаши видеофайлы на диске, белый список и папки проекта останутся на месте."
          )
        ) {
          return;
        }
        try {
          detachAllVideos();
          const workers =
            state.settings && state.settings.workers > 0
              ? state.settings.workers
              : 8;
          state.scanStartedWallMs = Date.now();
          const res = await apiPost("/api/scan/reset-cache", { workers });
          if (res.snapshot) applySnapshot(res.snapshot);
          if (res.scan_status) renderScanCockpit(res.scan_status);
          startScanPolling();
          showToast("Кэш проекта очищен — запущено полное сканирование с 0%");
        } catch (e) {
          showToast(e.message, true);
        }
      };
    }
    if ($("btn-dismiss-scan-error")) {
      $("btn-dismiss-scan-error").onclick = () =>
        $("scan-error-banner").classList.add("hidden");
    }
    window.addEventListener("focus", () => {
      if (!state.scanPollTimer) updateDocumentTitle(null);
    });

    // Bulk Auto-Safe select (recorded in LIFO History!)
    $("btn-select-autosafe").onclick = async () => {
      if (!state.snap) return;
      const prevIds = Array.from(state.stagedIds);
      let added = 0;
      for (const cl of state.snap.clusters) {
        if (cl.triage_bucket !== "auto_safe") continue;
        for (const m of cl.members) {
          if (!m.is_canonical && m.warnings.length === 0) {
            if (!state.stagedIds.has(m.item_id)) added++;
            state.stagedIds.add(m.item_id);
          }
        }
      }
      updateHeaderAndTabs();
      renderClusterRail();
      await flushDraftNow();
      if (added > 0 && state.appVersion !== "1.1") {
        try {
          const rec = await apiPost("/api/history/record", {
            action_type: "stage_autosafe",
            summary: `Отмечено ${added} авто-безопасных дублей`,
            payload: { previous_staged_ids: prevIds },
          });
          state.actionHistory = rec.action_history || [];
          renderHistoryDrawer();
        } catch (_) {}
      }
      showToast(`Отмечено ${added} безопасных дубликатов (все Эталоны сохранены)`);
    };

    $("btn-clear-selection").onclick = async () => {
      const prevIds = Array.from(state.stagedIds);
      if (prevIds.length === 0) return;
      state.stagedIds.clear();
      updateHeaderAndTabs();
      renderClusterRail();
      updateCandidateSelectionStyles();
      await flushDraftNow();
      if (state.appVersion !== "1.1") {
        try {
          const rec = await apiPost("/api/history/record", {
            action_type: "clear_stage",
            summary: `Сброшен выбор (${prevIds.length} ф.)`,
            payload: { previous_staged_ids: prevIds },
          });
          state.actionHistory = rec.action_history || [];
          renderHistoryDrawer();
        } catch (_) {}
      }
    };

    // Sync video events
    const vL = $("vid-left");
    vL.addEventListener("play", () => syncRightToLeft(true));
    vL.addEventListener("pause", () => {
      if ($("chk-sync-lock").checked) $("vid-right").pause();
    });
    vL.addEventListener("seeked", () => syncRightToLeft(true));
    vL.addEventListener("timeupdate", () => syncRightToLeft(false));

    $("btn-play-pause").onclick = () => {
      if (vL.paused) vL.play().catch(() => {});
      else vL.pause();
    };
    $("btn-step-back").onclick = () => {
      vL.currentTime = Math.max(0, vL.currentTime - 2.0);
      syncRightToLeft(true);
    };
    $("btn-step-fwd").onclick = () => {
      vL.currentTime = vL.currentTime + 2.0;
      syncRightToLeft(true);
    };
    $("sel-audio-source").onchange = () => applyAudioRouting();

    $("btn-off-minus").onclick = () => {
      state.manualOffsetDelta -= 0.25;
      renderArena();
      syncRightToLeft(true);
    };
    $("btn-off-plus").onclick = () => {
      state.manualOffsetDelta += 0.25;
      renderArena();
      syncRightToLeft(true);
    };
    $("btn-off-reset").onclick = () => {
      state.manualOffsetDelta = 0.0;
      renderArena();
      syncRightToLeft(true);
    };

    const blinkBtn = $("btn-blink-diff");
    blinkBtn.onmousedown = () => setBlinkOverlay(true);
    blinkBtn.onmouseup = () => setBlinkOverlay(false);
    blinkBtn.onmouseleave = () => setBlinkOverlay(false);

    // Copy paths
    $("btn-copy-left").onclick = () => {
      navigator.clipboard?.writeText($("left-path").textContent || "");
      showToast("Путь эталона скопирован");
    };
    $("btn-copy-right").onclick = () => {
      navigator.clipboard?.writeText($("right-path").textContent || "");
      showToast("Путь кандидата скопирован");
    };

    // Triage actions
    $("btn-toggle-quarantine").onclick = () => {
      const ctx = getActiveClusterAndPair();
      if (ctx) toggleStageItem(ctx.cand.item_id);
    };

    $("btn-make-canonical").onclick = async () => {
      const ctx = getActiveClusterAndPair();
      if (!ctx) return;
      try {
        state.stagedIds.delete(ctx.cand.item_id);
        const snap = await apiPost("/api/cluster/set-canonical", {
          cluster_key: ctx.cluster.cluster_key,
          item_id: ctx.cand.item_id,
        });
        if (snap.action_history) state.actionHistory = snap.action_history;
        state.selectedCandidateId = null;
        applySnapshot(snap);
        renderHistoryDrawer();
        scheduleDraftSave();
        showToast("Эталон кластера обновлён");
      } catch (e) {
        showToast(e.message, true);
      }
    };

    $("btn-ignore-member").onclick = async () => {
      const ctx = getActiveClusterAndPair();
      if (!ctx) return;
      try {
        state.stagedIds.delete(ctx.cand.item_id);
        const res = await apiPost("/api/whitelist/ignore-member", {
          cluster_key: ctx.cluster.cluster_key,
          item_id: ctx.cand.item_id,
        });
        if (res.action_history) state.actionHistory = res.action_history;
        state.selectedCandidateId = null;
        applySnapshot(res.snapshot);
        renderHistoryDrawer();
        scheduleDraftSave();
        showToast("Файл отделён в Белый список", false, () => {
          if (state.appVersion !== "1.1") {
            performHistoryUndo(null);
          } else {
            apiPost("/api/whitelist/unignore", { group_id: res.group_id }).then(
              applySnapshot
            );
          }
        });
      } catch (e) {
        showToast(e.message, true);
      }
    };

    // Quarantine Modal
    $("btn-execute-quarantine").onclick = () => openQuarantineModal();
    $("btn-modal-cancel").onclick = () =>
      $("modal-backdrop").classList.add("hidden");
    $("btn-modal-confirm").onclick = async () => {
      const ids = Array.from(state.stagedIds);
      const force = $("chk-force-override").checked;
      $("btn-modal-confirm").disabled = true;
      try {
        detachAllVideos();
        const res = await apiPost("/api/quarantine/execute", {
          item_ids: ids,
          snapshot_version: state.snap.snapshot_version,
          force_override_warnings: force,
        });
        $("modal-backdrop").classList.add("hidden");
        state.stagedIds.clear();
        if (res.action_history) state.actionHistory = res.action_history;
        applySnapshot(res.snapshot);
        renderHistoryDrawer();
        scheduleDraftSave();
        const batchId = res.result.batch_id;
        showToast(
          `Перемещено в карантин: ${res.result.moved_count} ф. (${fmtMB(
            res.result.moved_bytes
          )})`,
          false,
          async () => {
            if (state.appVersion !== "1.1") {
              await performHistoryUndo(null);
            } else {
              detachAllVideos();
              const u = await apiPost("/api/quarantine/undo", {
                batch_id: batchId,
              });
              applySnapshot(u.snapshot);
              showToast(`Откат выполнен (${u.result.restored_count} ф.)`);
            }
          }
        );
      } catch (e) {
        $("modal-backdrop").classList.add("hidden");
        showToast(e.message, true);
        renderArena();
      }
    };

    // Window close guards & shutdown beacon
    window.addEventListener("beforeunload", (ev) => {
      const scanRunning =
        (state.snap &&
          state.snap.scan_status &&
          state.snap.scan_status.in_progress) ||
        Boolean(state.scanPollTimer);
      if (scanRunning) {
        ev.preventDefault();
        ev.returnValue =
          "Сейчас идёт сканирование видео. Остановить скан и закрыть программу?";
        return ev.returnValue;
      }
    });

    window.addEventListener("pagehide", () => {
      if (state.appVersion === "1.1" || !navigator.sendBeacon) return;
      try {
        const blob = new Blob(
          [JSON.stringify({ csrf_token: state.csrfToken })],
          { type: "application/json" }
        );
        navigator.sendBeacon("/api/app/window-closed", blob);
      } catch (_) {}
    });

    // Global Keyboard Shortcuts
    window.addEventListener("keydown", (ev) => {
      if (state.mode !== "project") return;
      if (
        ev.target &&
        ["INPUT", "TEXTAREA", "SELECT"].includes(ev.target.tagName)
      ) {
        return;
      }
      for (const mid of [
        "modal-backdrop",
        "settings-modal",
        "rebind-modal",
        "purge-modal",
      ]) {
        if (!$(mid).classList.contains("hidden")) {
          if (ev.key === "Escape") $(mid).classList.add("hidden");
          return;
        }
      }
      if (state.activeTab !== "auto_safe" && state.activeTab !== "needs_review")
        return;

      if (ev.code === "Space") {
        ev.preventDefault();
        $("btn-play-pause").click();
      } else if (ev.key === "j" || ev.key === "J" || ev.key === "ArrowDown") {
        ev.preventDefault();
        stepCluster(1);
      } else if (ev.key === "k" || ev.key === "K" || ev.key === "ArrowUp") {
        ev.preventDefault();
        stepCluster(-1);
      } else if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        $("btn-step-back").click();
      } else if (ev.key === "ArrowRight") {
        ev.preventDefault();
        $("btn-step-fwd").click();
      } else if (["x", "X", "ч", "Ч"].includes(ev.key)) {
        ev.preventDefault();
        $("btn-toggle-quarantine").click();
      } else if (["s", "S", "ы", "Ы"].includes(ev.key)) {
        ev.preventDefault();
        $("btn-make-canonical").click();
      } else if (["i", "I", "ш", "Ш"].includes(ev.key)) {
        ev.preventDefault();
        $("btn-ignore-member").click();
      } else if (["d", "D", "в", "В"].includes(ev.key)) {
        ev.preventDefault();
        setBlinkOverlay(true);
      } else if (/^[1-9]$/.test(ev.key)) {
        const ctx = getActiveClusterAndPair();
        const idx = parseInt(ev.key, 10) - 1;
        if (ctx && ctx.candidates[idx]) {
          state.selectedCandidateId = ctx.candidates[idx].item_id;
          state.manualOffsetDelta = 0.0;
          renderArena();
          scheduleDraftSave();
        }
      }
    });

    window.addEventListener("keyup", (ev) => {
      if (["d", "D", "в", "В"].includes(ev.key)) {
        setBlinkOverlay(false);
      }
    });
  }

  async function init() {
    bindEvents();
    try {
      const boot = await apiGet("/api/app/bootstrap");
      applyBootstrap(boot);
      startHeartbeatLoop();
    } catch (e) {
      showToast(`Ошибка загрузки: ${e.message}`, true);
    }
  }

  window.addEventListener("DOMContentLoaded", init);
})();
