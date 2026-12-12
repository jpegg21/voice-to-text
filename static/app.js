const state = {
  config: null,
  jobs: [],
  activeJobId: null,
  activeJob: null,
  eventSource: null,
  activeTab: "text",
  editedTextByJob: {},
  lastSearchIndex: 0,
};

const els = {
  dropzone: document.getElementById("dropzone"),
  fileInput: document.getElementById("file-input"),
  pickFilesBtn: document.getElementById("pick-files-btn"),
  emptyPickBtn: document.getElementById("empty-pick-btn"),
  uploadProgressBox: document.getElementById("upload-progress-box"),
  uploadProgressLabel: document.getElementById("upload-progress-label"),
  uploadProgressPct: document.getElementById("upload-progress-pct"),
  uploadProgressBar: document.getElementById("upload-progress-bar"),
  localPathInput: document.getElementById("local-path-input"),
  localPathBtn: document.getElementById("local-path-btn"),
  deviceSelect: document.getElementById("device-select"),
  deviceHint: document.getElementById("device-hint"),
  modelSelect: document.getElementById("model-select"),
  modelHint: document.getElementById("model-hint"),
  modelDirsList: document.getElementById("model-dirs-list"),
  refreshModelsBtn: document.getElementById("refresh-models-btn"),
  addModelDirBtn: document.getElementById("add-model-dir-btn"),
  languageSelect: document.getElementById("language-select"),
  autoSaveCheckbox: document.getElementById("auto-save-checkbox"),
  outputDirInput: document.getElementById("output-dir-input"),
  browseFolderBtn: document.getElementById("browse-folder-btn"),
  resetFolderBtn: document.getElementById("reset-folder-btn"),
  openFolderBtn: document.getElementById("open-folder-btn"),
  bannerOpenFolderBtn: document.getElementById("banner-open-folder-btn"),
  jobsCount: document.getElementById("jobs-count"),
  jobsList: document.getElementById("jobs-list"),
  emptyState: document.getElementById("empty-state"),
  workspace: document.getElementById("workspace"),
  jobMediaBadge: document.getElementById("job-media-badge"),
  jobFilename: document.getElementById("job-filename"),
  jobMeta: document.getElementById("job-meta"),
  cancelJobBtn: document.getElementById("cancel-job-btn"),
  progressPanel: document.getElementById("progress-panel"),
  progressMessage: document.getElementById("progress-message"),
  progressPercent: document.getElementById("progress-percent"),
  progressBar: document.getElementById("progress-bar"),
  progressElapsedEta: document.getElementById("progress-elapsed-eta"),
  progressFinishTime: document.getElementById("progress-finish-time"),
  errorBanner: document.getElementById("error-banner"),
  cancelledBanner: document.getElementById("cancelled-banner"),
  savedBanner: document.getElementById("saved-banner"),
  savedBannerText: document.getElementById("saved-banner-text"),
  playerWrapper: document.getElementById("player-wrapper"),
  audioPlayer: document.getElementById("audio-player"),
  videoPlayer: document.getElementById("video-player"),
  tabText: document.getElementById("tab-text"),
  tabSegments: document.getElementById("tab-segments"),
  viewText: document.getElementById("view-text"),
  viewSegments: document.getElementById("view-segments"),
  searchInput: document.getElementById("search-input"),
  searchCount: document.getElementById("search-count"),
  includeTsCheckbox: document.getElementById("include-ts-checkbox"),
  copyBtn: document.getElementById("copy-btn"),
  saveAsBtn: document.getElementById("save-as-btn"),
  dlTxtBtn: document.getElementById("dl-txt-btn"),
  dlDocxBtn: document.getElementById("dl-docx-btn"),
  dlSrtBtn: document.getElementById("dl-srt-btn"),
  textarea: document.getElementById("transcript-textarea"),
  segmentsList: document.getElementById("segments-list"),
  toast: document.getElementById("toast"),
};

let toastTimer = null;
function showToast(text) {
  els.toast.textContent = text;
  els.toast.classList.remove("hidden");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 2500);
}

function formatDuration(seconds) {
  if (!seconds || seconds <= 0) return "00:00";
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, "0");
  const ss = String(s).padStart(2, "0");
  return h > 0 ? `${String(h).padStart(2, "0")}:${mm}:${ss}` : `${mm}:${ss}`;
}

function escapeHtml(str) {
  return str
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function highlightMatch(text, query) {
  if (!query) return escapeHtml(text);
  const safeQuery = query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(`(${safeQuery})`, "gi");
  return escapeHtml(text).replace(re, "<mark>$1</mark>");
}

function statusLabel(status, progress, etaSeconds) {
  switch (status) {
    case "queued":
      return "В очереди";
    case "inspecting":
      return "Проверка файла...";
    case "loading_model":
      return "Загрузка модели...";
    case "cancelling":
      return "Остановка...";
    case "transcribing": {
      const pct = `${Math.round(progress || 0)}%`;
      if (etaSeconds !== null && etaSeconds !== undefined && etaSeconds > 0) {
        return `${pct} • ~${formatDuration(etaSeconds)}`;
      }
      return `Распознавание ${pct}`;
    }
    case "completed":
      return "Готово";
    case "cancelled":
      return "Остановлено";
    case "error":
      return "Ошибка";
    default:
      return status;
  }
}

function isJobActive(status) {
  return ["queued", "inspecting", "loading_model", "transcribing", "cancelling"].includes(status);
}

function formatParagraphsClient(segments) {
  if (!segments || !segments.length) return "";
  const paragraphs = [];
  let parts = [];
  let sentenceCount = 0;
  let prevEnd = null;
  for (const seg of segments) {
    const text = (seg.text || "").replace(/\s+/g, " ").trim();
    if (!text) continue;
    const pause = prevEnd !== null ? seg.start - prevEnd : 0;
    if (parts.length && (pause >= 1.35 || (sentenceCount >= 5 && parts.join(" ").length >= 320))) {
      paragraphs.push(parts.join(" "));
      parts = [];
      sentenceCount = 0;
    }
    parts.push(text);
    if (/[.!?…]$/.test(text)) sentenceCount += 1;
    prevEnd = seg.end;
  }
  if (parts.length) paragraphs.push(parts.join(" "));
  return paragraphs.join("\n\n");
}

function formatTimestampedClient(segments) {
  if (!segments || !segments.length) return "";
  return segments
    .map((s) => `[${formatDuration(s.start)} → ${formatDuration(s.end)}] ${(s.text || "").trim()}`)
    .join("\n");
}

function currentBackend() {
  const devId = els.deviceSelect.value || state.config?.active_device || "cpu";
  return devId.startsWith("vulkan") ? "vulkan" : "cpu";
}

function updateDeviceHint() {
  if (!state.config?.devices) return;
  const dev = state.config.devices.find((d) => d.id === els.deviceSelect.value);
  if (!dev) return;
  if (dev.backend === "vulkan") {
    els.deviceHint.textContent = dev.runtime_ready
      ? "Ускорение на видеокарте через Vulkan (whisper.cpp)."
      : "При первом запуске скачается Vulkan-движок (~18 МБ).";
  } else {
    els.deviceHint.textContent = "Обработка на процессоре (faster-whisper).";
  }
}

function renderModelsDropdown(data, preferredModel = "") {
  const backend = data.backend || currentBackend();
  const prevModel =
    preferredModel ||
    localStorage.getItem(`selectedModel_${backend}`) ||
    data.recommended_model ||
    data.recommended ||
    "small";
  els.modelSelect.innerHTML = "";

  const installed = (data.models || []).filter((m) => m.cached);
  const available = (data.models || []).filter((m) => !m.cached);

  if (installed.length) {
    const grp = document.createElement("optgroup");
    grp.label = `✓ Найдены на ПК (${installed.length})`;
    for (const m of installed) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = `✓ ${m.label} (${m.size})`;
      grp.appendChild(opt);
    }
    els.modelSelect.appendChild(grp);
  }

  if (available.length) {
    const grp = document.createElement("optgroup");
    grp.label = "Доступны для скачивания";
    for (const m of available) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = `${m.label} (${m.size})`;
      grp.appendChild(opt);
    }
    els.modelSelect.appendChild(grp);
  }

  if ([...els.modelSelect.options].some((o) => o.value === prevModel)) {
    els.modelSelect.value = prevModel;
  } else if (data.recommended_model && [...els.modelSelect.options].some((o) => o.value === data.recommended_model)) {
    els.modelSelect.value = data.recommended_model;
  }
  updateModelHint();
  renderModelDirsChips(data.model_dirs || []);
}

function renderModelDirsChips(dirs) {
  els.modelDirsList.innerHTML = "";
  if (!dirs || !dirs.length) {
    els.modelDirsList.classList.add("hidden");
    return;
  }
  els.modelDirsList.classList.remove("hidden");
  for (const dir of dirs) {
    const chip = document.createElement("div");
    chip.className = "model-dir-chip";
    chip.title = dir;

    const txt = document.createElement("span");
    txt.textContent = `📁 ${dir}`;

    const rm = document.createElement("button");
    rm.type = "button";
    rm.textContent = "✕";
    rm.title = "Убрать папку из поиска";
    rm.addEventListener("click", () => removeModelDir(dir));

    chip.appendChild(txt);
    chip.appendChild(rm);
    els.modelDirsList.appendChild(chip);
  }
}

async function fetchConfig() {
  const res = await fetch("/api/config");
  if (!res.ok) return;
  const data = await res.json();
  state.config = data;

  els.deviceSelect.innerHTML = "";
  for (const d of data.devices || []) {
    const opt = document.createElement("option");
    opt.value = d.id;
    opt.textContent = d.label;
    els.deviceSelect.appendChild(opt);
  }
  const activeDev = data.active_device || data.recommended_device || "cpu";
  if ([...els.deviceSelect.options].some((o) => o.value === activeDev)) {
    els.deviceSelect.value = activeDev;
  }
  updateDeviceHint();

  const backend = data.backend || currentBackend();
  const userSavedModel = localStorage.getItem(`selectedModel_${backend}`);
  renderModelsDropdown(data, userSavedModel || data.recommended_model || "small");

  const prevLang = els.languageSelect.value || localStorage.getItem("selectedLang") || "auto";
  els.languageSelect.innerHTML = "";
  for (const lang of data.languages) {
    const opt = document.createElement("option");
    opt.value = lang.code;
    opt.textContent = lang.label;
    els.languageSelect.appendChild(opt);
  }
  if ([...els.languageSelect.options].some((o) => o.value === prevLang)) {
    els.languageSelect.value = prevLang;
  }

  if (data.output_dir && document.activeElement !== els.outputDirInput) {
    els.outputDirInput.value = data.output_dir;
  }
}

function updateModelHint() {
  if (!state.config) return;
  const m = state.config.models.find((x) => x.id === els.modelSelect.value);
  if (!m) return;
  const count = state.config.installed_models_count ?? state.config.models.filter((x) => x.cached).length;
  const prefix = m.cached
    ? `${m.description} • Готова офлайн.`
    : `${m.description} • Скачается (${m.size}) при первом запуске.`;

  const notes = [];
  if (count > 0) {
    notes.push(`Найдено для этого режима: ${count}.`);
  }
  const otherModels = state.config.other_backend_models || [];
  const otherName = state.config.other_backend_name || "";
  if (!m.cached && otherModels.length > 0) {
    const preview = otherModels.slice(0, 3).map((x) => String(x).split(/[\\/]/).pop()).join(", ");
    notes.push(`У вас есть модели для ${otherName} (${preview}), но для текущего движка нужен свой формат.`);
  }
  const ptModels = state.config.pt_models || [];
  if (!m.cached && ptModels.length > 0 && otherModels.length === 0) {
    notes.push(`В кэше найдены .pt файлы (${ptModels.join(", ")}), но они от обычного PyTorch Whisper и здесь не поддерживаются.`);
  }
  els.modelHint.textContent = [prefix, ...notes].join(" ");
}

async function refreshModels(showNotification = true) {
  const backend = currentBackend();
  const res = await fetch(`/api/models?backend=${encodeURIComponent(backend)}`);
  if (!res.ok) return;
  const data = await res.json();
  state.config = { ...(state.config || {}), ...data };
  renderModelsDropdown(state.config);
  if (showNotification) {
    showToast(`Найдено предустановленных моделей: ${data.installed_count}`);
  }
}

async function addModelDirDialog() {
  els.addModelDirBtn.disabled = true;
  try {
    const res = await fetch("/api/model-dirs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ browse: true, backend: currentBackend() }),
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || "Не удалось добавить папку с моделями");
      return;
    }
    if (!data.cancelled) {
      state.config = { ...(state.config || {}), ...data };
      renderModelsDropdown(state.config, data.recommended);
      showToast(`Найдено моделей на ПК: ${data.installed_count}`);
    }
  } finally {
    els.addModelDirBtn.disabled = false;
  }
}

async function removeModelDir(dirPath) {
  const res = await fetch(
    `/api/model-dirs?path=${encodeURIComponent(dirPath)}&backend=${encodeURIComponent(currentBackend())}`,
    { method: "DELETE" }
  );
  if (!res.ok) return;
  const data = await res.json();
  state.config = { ...(state.config || {}), ...data };
  renderModelsDropdown(state.config);
}

async function onDeviceChange() {
  const devId = els.deviceSelect.value;
  updateDeviceHint();
  await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ device: devId }),
  }).catch(() => {});

  const backend = currentBackend();
  const res = await fetch(`/api/models?backend=${encodeURIComponent(backend)}`);
  if (res.ok) {
    const data = await res.json();
    state.config = { ...(state.config || {}), ...data, active_device: devId };
    const saved = localStorage.getItem(`selectedModel_${backend}`);
    renderModelsDropdown(state.config, saved || data.recommended_model || "small");
  }
}

async function fetchJobs() {
  const res = await fetch("/api/jobs");
  if (!res.ok) return;
  const data = await res.json();
  state.jobs = data.jobs || [];
  renderJobsList();

  if (!state.activeJobId && state.jobs.length > 0) {
    await selectJob(state.jobs[0].id);
  }
}

function renderJobsList() {
  els.jobsCount.textContent = String(state.jobs.length);
  if (!state.jobs.length) {
    els.jobsList.innerHTML = '<div class="empty-list">Пока нет загруженных файлов</div>';
    return;
  }

  els.jobsList.innerHTML = "";
  for (const job of state.jobs) {
    const card = document.createElement("div");
    card.className = "job-item" + (job.id === state.activeJobId ? " active" : "");

    const statusClass =
      job.status === "completed"
        ? "completed"
        : job.status === "error"
        ? "error"
        : job.status === "cancelled"
        ? "cancelled"
        : "working";

    const top = document.createElement("div");
    top.className = "job-item-top";

    const name = document.createElement("div");
    name.className = "job-item-name";
    name.title = job.filename;
    name.textContent = `${job.media_type === "video" ? "🎬" : "🎵"} ${job.filename}`;

    const delBtn = document.createElement("button");
    delBtn.className = "job-delete-btn";
    delBtn.type = "button";
    delBtn.title = "Удалить из списка";
    delBtn.textContent = "✕";
    delBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      await deleteJob(job.id);
    });

    top.appendChild(name);
    top.appendChild(delBtn);

    const sub = document.createElement("div");
    sub.className = "job-item-sub";

    const st = document.createElement("span");
    st.className = `status-dot ${statusClass}`;
    st.textContent = `● ${statusLabel(job.status, job.progress, job.eta_seconds)}`;

    const dur = document.createElement("span");
    dur.textContent = job.duration > 0 ? formatDuration(job.duration) : "";

    sub.appendChild(st);
    sub.appendChild(dur);

    card.appendChild(top);
    card.appendChild(sub);
    card.addEventListener("click", () => selectJob(job.id));
    els.jobsList.appendChild(card);
  }
}

function updateJobSummaryInList(job) {
  const idx = state.jobs.findIndex((j) => j.id === job.id);
  const summary = {
    id: job.id,
    filename: job.filename,
    model: job.model,
    language: job.language,
    detected_language: job.detected_language || "",
    status: job.status,
    message: job.message || "",
    progress: job.progress || 0,
    duration: job.duration || 0,
    eta_seconds: job.eta_seconds ?? null,
    elapsed_seconds: job.elapsed_seconds || 0,
    speed_x: job.speed_x ?? null,
    media_type: job.media_type || "audio",
    has_media: Boolean(job.has_media),
    saved_dir: job.saved_dir || "",
    saved_files: job.saved_files || {},
    segment_count: (job.segments || []).length,
    created_at: job.created_at || Date.now() / 1000,
    error: job.error || "",
  };
  if (idx >= 0) {
    state.jobs[idx] = { ...state.jobs[idx], ...summary };
  } else {
    state.jobs.unshift(summary);
  }
  renderJobsList();
}

function closeEventSource() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
}

function syncTimingAnchor(job, payload = null) {
  const src = payload || job;
  job._syncAtMs = Date.now();
  job._baseElapsed = Number(src.elapsed_seconds || 0);
  job._baseEta = src.eta_seconds !== undefined ? src.eta_seconds : null;
  if (src.speed_x !== undefined) job.speed_x = src.speed_x;
  if (src.eta_seconds !== undefined) job.eta_seconds = src.eta_seconds;
  if (src.elapsed_seconds !== undefined) job.elapsed_seconds = src.elapsed_seconds;
}

function updateProgressTimingUI() {
  const job = state.activeJob;
  if (!job || !isJobActive(job.status)) return;

  const sinceSync = job._syncAtMs ? Math.max(0, (Date.now() - job._syncAtMs) / 1000) : 0;
  const liveElapsed = (job._baseElapsed ?? job.elapsed_seconds ?? 0) + (job.status === "queued" ? 0 : sinceSync);
  const leftParts = [`Прошло: ${formatDuration(liveElapsed)}`];

  const baseEta = job._baseEta !== undefined ? job._baseEta : job.eta_seconds;
  if (job.status === "transcribing" && baseEta !== null && baseEta !== undefined) {
    const liveEta = Math.max(1, baseEta - sinceSync);
    leftParts.push(`Осталось: ~${formatDuration(liveEta)}`);
    if (job.speed_x) {
      leftParts.push(`Скорость: ${job.speed_x}×`);
    }
    const finishDate = new Date(Date.now() + liveEta * 1000);
    const finishOpts = liveEta < 90
      ? { hour: "2-digit", minute: "2-digit", second: "2-digit" }
      : { hour: "2-digit", minute: "2-digit" };
    const finishStr = finishDate.toLocaleTimeString("ru-RU", finishOpts);
    els.progressFinishTime.textContent = `Закончит примерно в ${finishStr}`;
  } else if (job.status === "cancelling") {
    els.progressFinishTime.textContent = "Остановка распознавания...";
  } else if (job.status === "queued") {
    els.progressFinishTime.textContent = "Ожидает очереди...";
  } else if (job.status === "loading_model") {
    els.progressFinishTime.textContent = "Загрузка модели...";
  } else {
    els.progressFinishTime.textContent = "Подсчёт времени завершения...";
  }

  els.progressElapsedEta.textContent = leftParts.join(" • ");
}

setInterval(() => {
  if (state.activeJob && isJobActive(state.activeJob.status)) {
    updateProgressTimingUI();
  }
}, 1000);

async function selectJob(jobId) {
  state.activeJobId = jobId;
  renderJobsList();
  closeEventSource();

  const res = await fetch(`/api/jobs/${jobId}`);
  if (!res.ok) return;
  const data = await res.json();
  state.activeJob = data.job;
  syncTimingAnchor(state.activeJob);
  renderWorkspace(true);

  if (isJobActive(state.activeJob.status)) {
    subscribeToJob(jobId);
  }
}

function subscribeToJob(jobId) {
  closeEventSource();
  const es = new EventSource(`/api/jobs/${jobId}/events`);
  state.eventSource = es;

  es.addEventListener("snapshot", (ev) => {
    const job = JSON.parse(ev.data);
    if (state.activeJobId !== jobId) return;
    state.activeJob = job;
    syncTimingAnchor(state.activeJob);
    updateJobSummaryInList(job);
    renderWorkspace(false);
  });

  es.addEventListener("status", (ev) => {
    const payload = JSON.parse(ev.data);
    if (!state.activeJob || state.activeJob.id !== jobId) return;
    state.activeJob.status = payload.status;
    state.activeJob.message = payload.message || "";
    if (payload.duration) state.activeJob.duration = payload.duration;
    if (payload.detected_language) state.activeJob.detected_language = payload.detected_language;
    if (payload.progress !== undefined) state.activeJob.progress = payload.progress;
    syncTimingAnchor(state.activeJob, payload);
    updateJobSummaryInList(state.activeJob);
    renderWorkspace(false);
  });

  es.addEventListener("segment", (ev) => {
    const payload = JSON.parse(ev.data);
    if (!state.activeJob || state.activeJob.id !== jobId) return;
    const seg = payload.segment;
    const existing = state.activeJob.segments || [];
    if (!existing.some((s) => s.id === seg.id)) {
      existing.push(seg);
    }
    state.activeJob.segments = existing;
    state.activeJob.progress = payload.progress;
    state.activeJob.text = formatParagraphsClient(existing);
    state.activeJob.timestamped_text = formatTimestampedClient(existing);
    syncTimingAnchor(state.activeJob, payload);
    updateJobSummaryInList(state.activeJob);
    renderWorkspace(false);
  });

  es.addEventListener("completed", async (ev) => {
    const job = JSON.parse(ev.data);
    if (state.activeJob && state.activeJob.id === jobId) {
      state.activeJob = job;
      renderWorkspace(false);
    }
    updateJobSummaryInList(job);
    closeEventSource();
    await fetchConfig();
    showToast(`Готово: ${job.filename}`);
  });

  es.addEventListener("cancelled", (ev) => {
    const job = JSON.parse(ev.data);
    if (state.activeJob && state.activeJob.id === jobId) {
      state.activeJob = job;
      renderWorkspace(false);
    }
    updateJobSummaryInList(job);
    closeEventSource();
    showToast("Распознавание остановлено");
  });

  es.addEventListener("error", (ev) => {
    if (ev.data) {
      const job = JSON.parse(ev.data);
      if (state.activeJob && state.activeJob.id === jobId) {
        state.activeJob = job;
        renderWorkspace(false);
      }
      updateJobSummaryInList(job);
      closeEventSource();
    }
  });
}

function getActiveMediaPlayer() {
  const job = state.activeJob;
  if (!job || !job.has_media) return null;
  return job.media_type === "video" ? els.videoPlayer : els.audioPlayer;
}

function setupMediaPlayer(job) {
  els.audioPlayer.pause();
  els.videoPlayer.pause();

  if (!job.has_media) {
    els.playerWrapper.classList.add("hidden");
    els.audioPlayer.classList.add("hidden");
    els.videoPlayer.classList.add("hidden");
    els.audioPlayer.removeAttribute("src");
    els.videoPlayer.removeAttribute("src");
    return;
  }

  const mediaUrl = `/api/jobs/${job.id}/media`;
  els.playerWrapper.classList.remove("hidden");

  if (job.media_type === "video") {
    els.audioPlayer.classList.add("hidden");
    els.audioPlayer.removeAttribute("src");
    els.videoPlayer.classList.remove("hidden");
    if (els.videoPlayer.dataset.jobId !== job.id) {
      els.videoPlayer.src = mediaUrl;
      els.videoPlayer.dataset.jobId = job.id;
    }
  } else {
    els.videoPlayer.classList.add("hidden");
    els.videoPlayer.removeAttribute("src");
    els.audioPlayer.classList.remove("hidden");
    if (els.audioPlayer.dataset.jobId !== job.id) {
      els.audioPlayer.src = mediaUrl;
      els.audioPlayer.dataset.jobId = job.id;
    }
  }
}

function renderWorkspace(reloadPlayer) {
  const job = state.activeJob;
  if (!job) {
    els.emptyState.classList.remove("hidden");
    els.workspace.classList.add("hidden");
    return;
  }

  els.emptyState.classList.add("hidden");
  els.workspace.classList.remove("hidden");

  els.jobMediaBadge.textContent = job.media_type === "video" ? "ВИДЕО" : "АУДИО";
  els.jobFilename.textContent = job.filename;

  const metaParts = [
    `${job.device_label || (job.device?.startsWith("vulkan") ? "GPU Vulkan" : "CPU")}`,
    `Модель: ${job.model_label || job.model}`,
  ];
  if (job.duration > 0) metaParts.push(`Длительность: ${formatDuration(job.duration)}`);
  if (job.detected_language) metaParts.push(`Язык: ${job.detected_language.toUpperCase()}`);
  if (job.segments && job.segments.length) metaParts.push(`Фраз: ${job.segments.length}`);
  if (job.status === "completed" && job.elapsed_seconds > 0) {
    const took = job.elapsed_seconds < 1 ? "меньше 1 сек" : formatDuration(job.elapsed_seconds);
    metaParts.push(`Обработано за ${took}`);
  } else if (job.status === "cancelled") {
    metaParts.push("Остановлено пользователем");
  }
  els.jobMeta.textContent = metaParts.join(" • ");

  const active = isJobActive(job.status);
  els.cancelJobBtn.classList.toggle("hidden", !active);
  const isCancelling = job.status === "cancelling";
  els.cancelJobBtn.disabled = isCancelling;
  els.cancelJobBtn.textContent = isCancelling ? "Остановка..." : "Остановить";

  els.progressPanel.classList.toggle("hidden", !active);
  if (active) {
    const pct = Math.round(job.progress || 0);
    els.progressMessage.textContent = job.message || "Обработка...";
    els.progressPercent.textContent = `${pct}%`;
    els.progressBar.style.width = `${pct}%`;
    updateProgressTimingUI();
  }

  if (job.status === "error" && job.error) {
    els.errorBanner.textContent = `Ошибка распознавания: ${job.error}`;
    els.errorBanner.classList.remove("hidden");
  } else {
    els.errorBanner.classList.add("hidden");
  }

  if (job.status === "cancelled") {
    const partial = (job.segments || []).length > 0;
    els.cancelledBanner.textContent = partial
      ? "⏹ Вы остановили распознавание. Успевшие расшифроваться фразы доступны ниже."
      : "⏹ Вы остановили распознавание.";
    els.cancelledBanner.classList.remove("hidden");
  } else {
    els.cancelledBanner.classList.add("hidden");
  }

  const saved = job.saved_files || {};
  if (job.status === "completed" && (saved.txt || saved.docx)) {
    const filesList = [saved.txt, saved.docx].filter(Boolean).join("  и  ");
    els.savedBannerText.textContent = `✓ Документы сохранены: ${filesList}`;
    els.savedBanner.classList.remove("hidden");
  } else {
    els.savedBanner.classList.add("hidden");
  }

  if (reloadPlayer) {
    setupMediaPlayer(job);
  }

  renderTranscriptViews();
}

function renderTranscriptViews() {
  const job = state.activeJob;
  if (!job) return;

  const includeTs = els.includeTsCheckbox.checked;
  const query = els.searchInput.value.trim();

  // Plain / Timestamped textarea
  const customKey = `${job.id}:${includeTs ? "ts" : "plain"}`;
  let displayText;
  if (state.editedTextByJob[customKey] !== undefined && !isJobActive(job.status)) {
    displayText = state.editedTextByJob[customKey];
  } else {
    displayText = includeTs
      ? job.timestamped_text || formatTimestampedClient(job.segments || [])
      : job.text || formatParagraphsClient(job.segments || []);
  }

  if (els.textarea.value !== displayText) {
    const wasAtBottom =
      els.textarea.scrollHeight - els.textarea.scrollTop - els.textarea.clientHeight < 40;
    els.textarea.value = displayText;
    if (isJobActive(job.status) && wasAtBottom) {
      els.textarea.scrollTop = els.textarea.scrollHeight;
    }
  }

  // Segments view
  const segments = job.segments || [];
  const qLower = query.toLowerCase();
  const filtered = qLower
    ? segments.filter((s) => (s.text || "").toLowerCase().includes(qLower))
    : segments;

  if (query) {
    if (state.activeTab === "segments") {
      els.searchCount.textContent = `Найдено: ${filtered.length}`;
    } else {
      const safe = query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const matches = (displayText.match(new RegExp(safe, "gi")) || []).length;
      els.searchCount.textContent = `Совпадений: ${matches}`;
    }
  } else {
    els.searchCount.textContent = "";
  }

  if (!filtered.length) {
    els.segmentsList.innerHTML = `<div class="empty-list">${
      segments.length ? "Ничего не найдено по запросу" : "Распознанные фразы появятся здесь"
    }</div>`;
  } else {
    const fragment = document.createDocumentFragment();
    for (const seg of filtered) {
      const row = document.createElement("div");
      row.className = "segment-row";
      row.dataset.start = String(seg.start);
      row.dataset.end = String(seg.end);

      const timeEl = document.createElement("div");
      timeEl.className = "segment-time";
      timeEl.textContent = `${formatDuration(seg.start)} → ${formatDuration(seg.end)}`;

      const textEl = document.createElement("div");
      textEl.className = "segment-text";
      textEl.innerHTML = highlightMatch(seg.text || "", query);

      row.appendChild(timeEl);
      row.appendChild(textEl);
      row.addEventListener("click", () => seekTo(seg.start));
      fragment.appendChild(row);
    }
    els.segmentsList.innerHTML = "";
    els.segmentsList.appendChild(fragment);
  }

  const hasContent = segments.length > 0 || Boolean(displayText);
  els.copyBtn.disabled = !hasContent;
  els.saveAsBtn.disabled = !hasContent;
  els.dlTxtBtn.disabled = !hasContent;
  els.dlDocxBtn.disabled = !hasContent;
  els.dlSrtBtn.disabled = segments.length === 0;
}

function seekTo(seconds) {
  const player = getActiveMediaPlayer();
  if (!player) return;
  player.currentTime = Math.max(0, seconds);
  player.play().catch(() => {});
}

function syncActiveSegmentHighlight() {
  const player = getActiveMediaPlayer();
  if (!player || state.activeTab !== "segments") return;
  const t = player.currentTime;
  const rows = els.segmentsList.querySelectorAll(".segment-row");
  for (const row of rows) {
    const start = parseFloat(row.dataset.start || "0");
    const end = parseFloat(row.dataset.end || "0");
    row.classList.toggle("current", t >= start && t <= end + 0.15);
  }
}

els.audioPlayer.addEventListener("timeupdate", syncActiveSegmentHighlight);
els.videoPlayer.addEventListener("timeupdate", syncActiveSegmentHighlight);

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 Б";
  const units = ["Б", "КБ", "МБ", "ГБ"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(idx >= 2 ? 1 : 0)} ${units[idx]}`;
}

function uploadSingleFileRaw(file, model, language, autoSave, outputDir, device) {
  return new Promise((resolve, reject) => {
    const params = new URLSearchParams({
      filename: file.name,
      model,
      language,
      auto_save: String(autoSave),
      output_dir: outputDir || "",
      device: device || "cpu",
    });
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/transcribe-raw?${params.toString()}`);

    els.uploadProgressBox.classList.remove("hidden");
    els.uploadProgressLabel.textContent = `Загрузка: ${file.name}`;
    els.uploadProgressPct.textContent = "0%";
    els.uploadProgressBar.style.width = "0%";

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && ev.total > 0) {
        const pct = Math.min(100, Math.round((ev.loaded / ev.total) * 100));
        els.uploadProgressLabel.textContent = `${file.name} (${formatBytes(ev.loaded)} / ${formatBytes(ev.total)})`;
        els.uploadProgressPct.textContent = `${pct}%`;
        els.uploadProgressBar.style.width = `${pct}%`;
      }
    };

    xhr.onload = () => {
      try {
        const payload = JSON.parse(xhr.responseText || "{}");
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(payload);
        } else {
          reject(new Error(payload.detail || `Ошибка загрузки: ${file.name}`));
        }
      } catch {
        reject(new Error(`Ошибка сервера (${xhr.status}) для ${file.name}`));
      }
    };

    xhr.onerror = () => reject(new Error(`Сбой сети при отправке ${file.name}`));
    xhr.send(file);
  });
}

async function uploadFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;

  const model = els.modelSelect.value || "small";
  const language = els.languageSelect.value || "auto";
  const autoSave = els.autoSaveCheckbox.checked;
  const outputDir = els.outputDirInput.value.trim();
  const device = els.deviceSelect.value || "cpu";

  let firstJobId = null;
  try {
    for (const file of files) {
      try {
        const payload = await uploadSingleFileRaw(file, model, language, autoSave, outputDir, device);
        updateJobSummaryInList(payload.job);
        if (!firstJobId) firstJobId = payload.job.id;
      } catch (err) {
        showToast(err.message || `Ошибка: ${file.name}`);
      }
    }
  } finally {
    els.uploadProgressBox.classList.add("hidden");
  }

  if (firstJobId) {
    await selectJob(firstJobId);
  }
}

async function submitLocalPath() {
  const rawPath = els.localPathInput.value.trim();
  if (!rawPath) {
    showToast("Вставьте путь к аудио- или видеофайлу");
    return;
  }
  const model = els.modelSelect.value || "small";
  const language = els.languageSelect.value || "auto";
  const autoSave = els.autoSaveCheckbox.checked;
  const outputDir = els.outputDirInput.value.trim();
  const device = els.deviceSelect.value || "cpu";

  els.localPathBtn.disabled = true;
  try {
    const res = await fetch("/api/transcribe-path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        path: rawPath,
        model,
        language,
        auto_save: autoSave,
        output_dir: outputDir,
        device,
      }),
    });
    const payload = await res.json();
    if (!res.ok) {
      showToast(payload.detail || "Не удалось открыть файл");
      return;
    }
    els.localPathInput.value = "";
    updateJobSummaryInList(payload.job);
    await selectJob(payload.job.id);
    showToast(`Добавлен: ${payload.job.filename}`);
  } catch {
    showToast("Ошибка при обращении к локальному файлу");
  } finally {
    els.localPathBtn.disabled = false;
  }
}

async function deleteJob(jobId) {
  const res = await fetch(`/api/jobs/${jobId}`, { method: "DELETE" });
  if (!res.ok) return;
  state.jobs = state.jobs.filter((j) => j.id !== jobId);
  if (state.activeJobId === jobId) {
    closeEventSource();
    state.activeJobId = state.jobs[0]?.id || null;
    state.activeJob = null;
    if (state.activeJobId) {
      await selectJob(state.activeJobId);
    } else {
      renderWorkspace(true);
    }
  }
  renderJobsList();
}

function switchTab(tab) {
  state.activeTab = tab;
  const isText = tab === "text";
  els.tabText.classList.toggle("active", isText);
  els.tabSegments.classList.toggle("active", !isText);
  els.tabText.setAttribute("aria-selected", String(isText));
  els.tabSegments.setAttribute("aria-selected", String(!isText));
  els.viewText.classList.toggle("hidden", !isText);
  els.viewSegments.classList.toggle("hidden", isText);
  renderTranscriptViews();
}

async function copyTranscript() {
  const text = els.textarea.value;
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast("Текст скопирован в буфер обмена");
  } catch {
    els.textarea.focus();
    els.textarea.select();
    document.execCommand("copy");
    showToast("Текст скопирован");
  }
}

function downloadExport(fmt) {
  if (!state.activeJobId) return;
  const ts = els.includeTsCheckbox.checked ? "1" : "0";
  const url = `/api/jobs/${state.activeJobId}/export?fmt=${fmt}&timestamps=${ts}`;
  const link = document.createElement("a");
  link.href = url;
  document.body.appendChild(link);
  link.click();
  link.remove();
}

async function openTranscriptsFolder(customPath = "") {
  const res = await fetch("/api/open-transcripts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: customPath || "" }),
  });
  if (res.ok) {
    showToast("Папка сохранения открыта");
  } else {
    const payload = await res.json().catch(() => ({}));
    showToast(payload.detail || "Не удалось открыть папку");
  }
}

async function saveOutputDirSetting(rawDir) {
  try {
    const res = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ output_dir: rawDir }),
    });
    const payload = await res.json();
    if (!res.ok) {
      showToast(payload.detail || "Некорректный путь к папке");
      if (state.config?.output_dir) {
        els.outputDirInput.value = state.config.output_dir;
      }
      return;
    }
    els.outputDirInput.value = payload.output_dir;
    if (state.config) state.config.output_dir = payload.output_dir;
    showToast(`Папка сохранения: ${payload.output_dir}`);
  } catch {
    showToast("Ошибка сохранения настройки папки");
  }
}

async function browseOutputFolder() {
  els.browseFolderBtn.disabled = true;
  try {
    const res = await fetch("/api/browse-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ apply: true }),
    });
    const payload = await res.json();
    if (!res.ok) {
      showToast(payload.detail || "Не удалось открыть выбор папки");
      return;
    }
    if (!payload.cancelled && payload.output_dir) {
      els.outputDirInput.value = payload.output_dir;
      if (state.config) state.config.output_dir = payload.output_dir;
      showToast(`Выбрана папка: ${payload.output_dir}`);
    }
  } catch {
    showToast("Ошибка диалога выбора папки");
  } finally {
    els.browseFolderBtn.disabled = false;
  }
}

async function saveJobAsDialog() {
  if (!state.activeJobId || !state.activeJob) return;
  const ts = els.includeTsCheckbox.checked;
  const customKey = `${state.activeJob.id}:${ts ? "ts" : "plain"}`;
  const customText = state.editedTextByJob[customKey] !== undefined ? els.textarea.value : null;

  els.saveAsBtn.disabled = true;
  try {
    const res = await fetch(`/api/jobs/${state.activeJobId}/save`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        browse: true,
        fmt: "docx",
        timestamps: ts,
        custom_text: customText,
      }),
    });
    const payload = await res.json();
    if (!res.ok) {
      showToast(payload.detail || "Ошибка сохранения");
      return;
    }
    if (!payload.cancelled && payload.path) {
      showToast(`Сохранено: ${payload.path}`);
    }
  } catch {
    showToast("Ошибка при сохранении файла");
  } finally {
    els.saveAsBtn.disabled = false;
  }
}

// Event listeners
els.pickFilesBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  els.fileInput.click();
});
els.emptyPickBtn.addEventListener("click", () => els.fileInput.click());
els.dropzone.addEventListener("click", () => els.fileInput.click());
els.dropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    els.fileInput.click();
  }
});

els.fileInput.addEventListener("change", () => {
  if (els.fileInput.files?.length) {
    uploadFiles(els.fileInput.files);
    els.fileInput.value = "";
  }
});

["dragenter", "dragover"].forEach((evName) => {
  els.dropzone.addEventListener(evName, (e) => {
    e.preventDefault();
    els.dropzone.classList.add("dragover");
  });
});

["dragleave", "drop"].forEach((evName) => {
  els.dropzone.addEventListener(evName, (e) => {
    e.preventDefault();
    els.dropzone.classList.remove("dragover");
  });
});

els.dropzone.addEventListener("drop", (e) => {
  if (e.dataTransfer?.files?.length) {
    uploadFiles(e.dataTransfer.files);
  }
});

// Allow dropping onto the whole window too
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  e.preventDefault();
  if (e.dataTransfer?.files?.length && e.target !== els.dropzone) {
    uploadFiles(e.dataTransfer.files);
  }
});

els.deviceSelect.addEventListener("change", onDeviceChange);

els.modelSelect.addEventListener("change", () => {
  localStorage.setItem(`selectedModel_${currentBackend()}`, els.modelSelect.value);
  updateModelHint();
});

els.refreshModelsBtn.addEventListener("click", () => refreshModels(true));
els.addModelDirBtn.addEventListener("click", addModelDirDialog);

els.languageSelect.addEventListener("change", () => {
  localStorage.setItem("selectedLang", els.languageSelect.value);
});

els.tabText.addEventListener("click", () => switchTab("text"));
els.tabSegments.addEventListener("click", () => switchTab("segments"));
els.includeTsCheckbox.addEventListener("change", () => renderTranscriptViews());
els.searchInput.addEventListener("input", () => {
  state.lastSearchIndex = 0;
  renderTranscriptViews();
});

els.searchInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && state.activeTab === "text") {
    const q = els.searchInput.value.trim().toLowerCase();
    if (!q) return;
    const text = els.textarea.value.toLowerCase();
    let idx = text.indexOf(q, state.lastSearchIndex);
    if (idx < 0) idx = text.indexOf(q, 0);
    if (idx >= 0) {
      els.textarea.focus();
      els.textarea.setSelectionRange(idx, idx + q.length);
      state.lastSearchIndex = idx + q.length;
    }
  }
});

els.textarea.addEventListener("input", () => {
  if (!state.activeJob || isJobActive(state.activeJob.status)) return;
  const key = `${state.activeJob.id}:${els.includeTsCheckbox.checked ? "ts" : "plain"}`;
  state.editedTextByJob[key] = els.textarea.value;
});

els.copyBtn.addEventListener("click", copyTranscript);
els.saveAsBtn.addEventListener("click", saveJobAsDialog);
els.dlTxtBtn.addEventListener("click", () => downloadExport("txt"));
els.dlDocxBtn.addEventListener("click", () => downloadExport("docx"));
els.dlSrtBtn.addEventListener("click", () => downloadExport("srt"));
els.openFolderBtn.addEventListener("click", () => openTranscriptsFolder(els.outputDirInput.value.trim()));
els.bannerOpenFolderBtn.addEventListener("click", () => openTranscriptsFolder(state.activeJob?.saved_dir || ""));

els.browseFolderBtn.addEventListener("click", browseOutputFolder);
els.resetFolderBtn.addEventListener("click", () => saveOutputDirSetting(""));
els.outputDirInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    saveOutputDirSetting(els.outputDirInput.value);
    els.outputDirInput.blur();
  }
});
els.outputDirInput.addEventListener("change", () => {
  saveOutputDirSetting(els.outputDirInput.value);
});

els.cancelJobBtn.addEventListener("click", async () => {
  if (!state.activeJobId || !state.activeJob) return;
  const targetId = state.activeJobId;
  els.cancelJobBtn.disabled = true;
  els.cancelJobBtn.textContent = "Остановка...";
  if (isJobActive(state.activeJob.status)) {
    state.activeJob.status = "cancelling";
    state.activeJob.message = "Остановка распознавания...";
    updateJobSummaryInList(state.activeJob);
    renderWorkspace(false);
  }
  try {
    const res = await fetch(`/api/jobs/${targetId}/cancel`, { method: "POST" });
    if (res.ok) {
      const payload = await res.json();
      if (payload.job && state.activeJobId === targetId) {
        state.activeJob = payload.job;
        updateJobSummaryInList(payload.job);
        renderWorkspace(false);
        if (payload.job.status === "cancelled") {
          closeEventSource();
          showToast("Распознавание остановлено");
        }
      }
    }
  } catch {
    showToast("Не удалось отправить сигнал остановки");
  }
});

els.localPathBtn.addEventListener("click", submitLocalPath);
els.localPathInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    submitLocalPath();
  }
});

// Init
(async function init() {
  await fetchConfig();
  await fetchJobs();
})();
