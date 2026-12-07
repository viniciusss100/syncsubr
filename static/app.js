(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const state = { token: "", config: null, jobsTimer: null };

  const textFields = ["public_base_url", "audio_stream", "token", "user_agent"];
  const numberFields = [
    "max_candidates",
    "prewarm_candidates",
    "sync_wait_seconds",
    "max_concurrent_jobs",
    "stream_cache_minutes",
    "max_offset_seconds",
    "sample_duration_seconds",
    "min_zscore",
    "min_peak_ratio",
    "min_score",
    "min_speech_seconds",
    "wall_budget_seconds",
    "stall_timeout_seconds",
    "speech_cache_max_entries",
    "job_ttl_hours",
  ];

  function toast(message, ok = true) {
    const el = $("toast");
    el.textContent = message;
    el.classList.remove("hidden", "toast-ok", "toast-error");
    el.classList.add(ok ? "toast-ok" : "toast-error");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => el.classList.add("hidden"), 4200);
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function fmtDate(timestamp) {
    if (!timestamp) return "—";
    try {
      return new Date(Number(timestamp) * 1000).toLocaleString("pt-BR");
    } catch {
      return "—";
    }
  }

  function fmtOffset(ms) {
    if (ms === null || ms === undefined) return "—";
    const seconds = Number(ms) / 1000;
    if (!Number.isFinite(seconds)) return "—";
    return `${seconds >= 0 ? "+" : ""}${seconds.toFixed(2)} s`;
  }

  function fmtBytes(bytes) {
    const value = Number(bytes) || 0;
    if (value < 1024) return `${value} B`;
    if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KB`;
    if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MB`;
    return `${(value / 1024 ** 3).toFixed(2)} GB`;
  }

  function fmtNumber(value, digits = 2) {
    if (value === null || value === undefined || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? number.toFixed(digits) : "—";
  }

  function showLogin(message = "") {
    $("login").classList.remove("hidden");
    $("loginError").textContent = message;
    setTimeout(() => $("loginToken").focus(), 50);
  }

  function hideLogin() {
    $("login").classList.add("hidden");
  }

  function setHealth(ok, text) {
    const el = $("health");
    el.textContent = text;
    el.className = `badge ${ok ? "badge-ok" : "badge-error"}`;
  }

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (state.token) headers["X-Token"] = state.token;
    if (options.body !== undefined && typeof options.body !== "string") {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.body);
    }
    const response = await fetch(path, Object.assign({}, options, { headers }));
    if (response.status === 401) {
      showLogin("Token inválido ou ausente.");
      throw new Error("unauthorized");
    }
    const isJson = (response.headers.get("content-type") || "").includes("application/json");
    const payload = isJson ? await response.json() : await response.text();
    if (!response.ok) {
      const detail = isJson ? payload.detail || payload.error || JSON.stringify(payload) : payload;
      throw new Error(detail || `HTTP ${response.status}`);
    }
    return payload;
  }

  function fillConfig(cfg) {
    state.config = cfg;
    $("subtitle_addons").value = (cfg.subtitle_addons || []).join("\n");
    const streamStatus = $("streamAddonStatus");
    if (streamStatus) {
      const configured = Boolean(cfg.stream_addons_configured);
      streamStatus.textContent = configured
        ? `Configurado via .env (${cfg.stream_addons_count || 0} add-on(s)). A URL não é exibida por segurança.`
        : "Não configurado. Defina SYNCSUBR_STREAM_ADDONS no .env e reinicie o container.";
      streamStatus.classList.toggle("env-warn", !configured);
    }
    $("preferred_languages").value = (cfg.preferred_languages || []).join(", ");
    for (const field of textFields) {
      if ($(field)) $(field).value = cfg[field] ?? "";
    }
    for (const field of numberFields) {
      if ($(field)) $(field).value = cfg[field] ?? "";
    }
    if ($("prefer_embedded_subtitles")) {
      $("prefer_embedded_subtitles").value = String(cfg.prefer_embedded_subtitles ?? true);
    }
  }

  function collectConfig() {
    const payload = {
      subtitle_addons: $("subtitle_addons").value.split(/\r?\n/).map((v) => v.trim()).filter(Boolean),
      preferred_languages: $("preferred_languages").value.split(",").map((v) => v.trim()).filter(Boolean),
    };
    for (const field of textFields) {
      if ($(field)) payload[field] = $(field).value.trim();
    }
    for (const field of numberFields) {
      if (!$(field)) continue;
      const raw = $(field).value.trim();
      if (raw === "") continue;
      const number = Number(raw);
      if (!Number.isFinite(number)) throw new Error(`Valor inválido em ${field}.`);
      payload[field] = field === "max_offset_seconds" || field.endsWith("_seconds") ||
        field.startsWith("min_") || field === "sample_duration_seconds" || field === "wall_budget_seconds"
        ? number
        : Math.trunc(number);
    }
    if ($("prefer_embedded_subtitles")) {
      payload.prefer_embedded_subtitles = $("prefer_embedded_subtitles").value === "true";
    }
    return payload;
  }

  function renderStats(stats) {
    const el = $("stats");
    if (!el) return;
    const items = [
      ["Legendas sincronizadas", stats.jobs?.done || 0],
      ["Falhas", stats.jobs?.failed || 0],
      ["Na fila", (stats.jobs?.pending || 0) + (stats.jobs?.running || 0)],
      ["Cache de fala", `${stats.speech_cache_entries || 0} (${fmtBytes(stats.speech_cache_bytes)})`],
      ["Arquivos prontos", stats.synced_subtitles || 0],
    ];
    el.innerHTML = items
      .map(([label, value]) => `<span class="chip"><strong>${escapeHtml(value)}</strong> ${escapeHtml(label)}</span>`)
      .join("");
  }

  async function loadConfig() {
    const data = await api("/api/config");
    fillConfig(data.config);
    $("addonUrl").value = data.addon_url;
    $("logout").classList.remove("hidden");
    hideLogin();
    setHealth(true, `online v${data.version}`);
    renderStats(data.stats || {});
    const stats = await api("/api/stats").catch(() => null);
    if (stats) renderStats(stats);
    startJobsRefresh();
    loadJobs();
  }

  async function saveConfig() {
    const button = $("saveConfig");
    button.disabled = true;
    $("configStatus").textContent = "salvando…";
    try {
      const payload = collectConfig();
      const data = await api("/api/config", { method: "POST", body: payload });
      fillConfig(data.config);
      state.token = data.config.token;
      localStorage.setItem("syncsubr_token", state.token);
      $("addonUrl").value = data.addon_url;
      $("configStatus").textContent = `salvo às ${new Date().toLocaleTimeString("pt-BR")}`;
      toast("Configuração salva.");
      await loadConfig();
    } catch (error) {
      $("configStatus").textContent = "";
      if (error.message !== "unauthorized") toast(error.message, false);
    } finally {
      button.disabled = false;
    }
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("Copiado.");
    } catch {
      const input = $("addonUrl");
      input.select();
      document.execCommand("copy");
      toast("Copiado.");
    }
  }

  function statusBadge(job) {
    const status = job.status || "pending";
    if (status === "done") return `<span class="badge badge-ok">sincronizada</span>`;
    if (status === "running") return `<span class="badge badge-info">processando</span>`;
    if (status === "pending") return `<span class="badge badge-muted">na fila</span>`;
    const reasonLabels = {
      "low-confidence": "baixa confiança",
      "insufficient-speech": "pouca fala",
      "media-placeholder": "fonte inválida (placeholder)",
      "no-audio": "fonte sem áudio",
      "media-not-found": "áudio não localizado",
      "no-stream-addon": "sem add-on de stream",
      "fps-drift-mismatch": "FPS incompatível",
      "aligner-failed": "falha no alinhador",
      "offset-out-of-range": "offset fora do limite",
      "empty-subtitle-speech": "legenda sem fala",
      "subtitle-format-unsupported": "formato não suportado",
      "job-error": "erro",
    };
    const reason = reasonLabels[job.reason] || job.reason || "falhou";
    return `<span class="badge badge-error" title="${escapeHtml(job.detail || "")}">${escapeHtml(reason)}</span>`;
  }

  function renderJobs(jobs) {
    const body = $("jobsBody");
    if (!jobs || !jobs.length) {
      body.innerHTML = `<tr><td colspan="7" class="muted">Nenhum job ainda.</td></tr>`;
      return;
    }
    body.innerHTML = jobs
      .map((job) => {
        const title = `${job.video_id || ""} ${job.filename ? "· " + job.filename : ""}`.trim() || "—";
        const lang = job.lang ? `${job.lang}${job.label ? " · " + job.label : ""}` : (job.label || "—");
        const actions = [];
        if (job.download_url) {
          actions.push(`<a class="mini" href="${escapeHtml(job.download_url)}">baixar</a>`);
        }
        actions.push(`<button class="mini" data-action="retry" data-id="${escapeHtml(job.id)}">tentar</button>`);
        actions.push(`<button class="mini danger" data-action="delete" data-id="${escapeHtml(job.id)}">excluir</button>`);
        return `<tr>
          <td class="nowrap">${escapeHtml(fmtDate(job.updated_at))}</td>
          <td><span class="title-cell" title="${escapeHtml(title)}">${escapeHtml(title)}</span></td>
          <td><span class="title-cell" title="${escapeHtml(lang)}">${escapeHtml(lang)}</span></td>
          <td>${statusBadge(job)}</td>
          <td class="nowrap">${escapeHtml(fmtOffset(job.offset_ms))}</td>
          <td class="nowrap">${escapeHtml(fmtNumber(job.z_score))} / ${escapeHtml(fmtNumber(job.peak_ratio))}</td>
          <td class="nowrap">${actions.join(" ")}</td>
        </tr>`;
      })
      .join("");
  }

  async function loadJobs() {
    try {
      const data = await api("/api/jobs?limit=80");
      renderJobs(data.jobs);
      const stats = await api("/api/stats").catch(() => null);
      if (stats) renderStats(stats);
    } catch (error) {
      if (error.message !== "unauthorized") console.warn(error);
    }
  }

  function startJobsRefresh() {
    if (state.jobsTimer) return;
    state.jobsTimer = setInterval(() => {
      if (!document.hidden) loadJobs();
    }, 10000);
  }

  async function testSubtitles() {
    const out = $("testSubOut");
    out.textContent = "consultando…";
    try {
      const payload = {
        type: $("testSubType").value,
        id: $("testSubId").value.trim() || "tt0133093",
      };
      const data = await api("/api/test/subtitles", { method: "POST", body: payload });
      out.textContent = JSON.stringify(data, null, 2);
    } catch (error) {
      out.textContent = error.message;
    }
  }

  async function testStreams() {
    const out = $("testStreamOut");
    out.textContent = "consultando…";
    try {
      const payload = {
        type: $("testStreamType").value,
        id: $("testStreamId").value.trim() || "tt0133093",
        filename: $("testStreamFilename").value.trim(),
        video_hash: $("testStreamHash").value.trim(),
        video_size: $("testStreamSize").value.trim(),
      };
      const data = await api("/api/test/streams", { method: "POST", body: payload });
      out.textContent = JSON.stringify(data, null, 2);
    } catch (error) {
      out.textContent = error.message;
    }
  }

  async function manualSync() {
    const out = $("manualOut");
    const button = $("manualSync");
    out.textContent = "sincronizando… isso pode levar até 2 minutos.";
    button.disabled = true;
    let headers = {};
    const rawHeaders = $("manualHeaders").value.trim();
    if (rawHeaders) {
      try {
        headers = JSON.parse(rawHeaders);
      } catch {
        out.textContent = "Headers JSON inválido.";
        button.disabled = false;
        return;
      }
    }
    try {
      const payload = {
        subtitle_url: $("manualSubtitle").value.trim(),
        media_url: $("manualMedia").value.trim(),
        lang: $("manualLang").value.trim(),
        headers,
      };
      const data = await api("/api/sync", { method: "POST", body: payload });
      out.textContent = JSON.stringify(data, null, 2);
      loadJobs();
    } catch (error) {
      out.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  async function clearCache() {
    if (!confirm("Apagar o cache de streams e de vetores de fala?")) return;
    try {
      await api("/api/cache/clear", { method: "POST" });
      toast("Cache limpo.");
      loadJobs();
    } catch (error) {
      toast(error.message, false);
    }
  }

  async function jobAction(action, id) {
    if (action === "delete" && !confirm("Excluir este job e os arquivos?")) return;
    try {
      if (action === "retry") {
        await api(`/api/jobs/${id}/retry`, { method: "POST" });
        toast("Job reenfileirado.");
      } else {
        await api(`/api/jobs/${id}`, { method: "DELETE" });
        toast("Job excluído.");
      }
      loadJobs();
    } catch (error) {
      toast(error.message, false);
    }
  }

  function bind() {
    $("saveConfig").addEventListener("click", saveConfig);
    $("copyAddon").addEventListener("click", () => copyText($("addonUrl").value));
    $("clearCache").addEventListener("click", clearCache);
    $("testSubtitles").addEventListener("click", testSubtitles);
    $("testStreams").addEventListener("click", testStreams);
    $("manualSync").addEventListener("click", manualSync);
    $("refreshJobs").addEventListener("click", loadJobs);
    $("logout").addEventListener("click", () => {
      localStorage.removeItem("syncsubr_token");
      state.token = "";
      history.replaceState(null, "", "/");
      location.reload();
    });
    $("loginForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      state.token = $("loginToken").value.trim();
      if (!state.token) return;
      try {
        await loadConfig();
        localStorage.setItem("syncsubr_token", state.token);
        history.replaceState(null, "", `/?token=${encodeURIComponent(state.token)}`);
      } catch (error) {
        showLogin("Token inválido.");
      }
    });
    $("jobsBody").addEventListener("click", (event) => {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      jobAction(button.dataset.action, button.dataset.id);
    });
  }

  async function boot() {
    bind();
    const params = new URLSearchParams(location.search);
    const urlToken = params.get("token");
    state.token = urlToken || localStorage.getItem("syncsubr_token") || "";
    if (urlToken) {
      localStorage.setItem("syncsubr_token", urlToken);
      history.replaceState(null, "", "/?token=" + encodeURIComponent(urlToken));
    }
    const health = await fetch("/health").then((r) => r.json()).catch(() => null);
    if (health && health.ok) setHealth(true, `online v${health.version}`);
    else setHealth(false, "offline");

    if (!state.token) {
      showLogin();
      return;
    }
    try {
      await loadConfig();
    } catch (error) {
      if (error.message !== "unauthorized") showLogin(error.message);
    }
  }

  boot();
})();
