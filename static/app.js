(() => {
  "use strict";

  const TARGET_SR = 16000;
  const CLIP_SECONDS = 4.0;
  const CLIP_SAMPLES = 64000;
  const MIN_RECORDING_SECONDS = 0.15;
  const CLIP_WARN_DBFS = -1.0;
  const QUIET_WARN_DBFS = -30.0;

  const LS_KEYS = {
    speaker: "wd_speaker_id",
    language: "wd_language",
    task: "wd_task",
    captureMode: "wd_capture_mode",
    padTo4s: "wd_pad_to_4s",
    rawMic: "wd_raw_mic",
    micId: "wd_mic_id",
  };

  const state = {
    config: null,
    speakerId: "",
    speakers: [],
    phrases: [],
    stats: {
      total: 0,
      recorded: 0,
      skipped: 0,
      pending: 0,
      total_duration_s: 0,
      total_raw_duration_s: 0,
      exceeds_4s_count: 0,
      clipped_count: 0,
    },
    currentIndex: 0,
    filter: "all",
    search: "",
    editedTextByPhrase: {},
    draft: null, // { phraseId, wavBlob, wavBuffer, pcm16, metrics }
    draftUrl: null,
    isRecording: false,
    isStarting: false,
    isMonitoring: false,
    isSaving: false,
    pipelineToken: 0,
    audioCtx: null,
    mediaStream: null,
    sourceNode: null,
    captureNode: null,
    silentGain: null,
    recordedChunks: [],
    capturedInputSamples: 0,
    inputSampleRate: 48000,
    livePeakDbfs: -96.0,
    liveRmsDbfs: -96.0,
    rafId: null,
    toastTimer: null,
  };

  const els = {
    specBadge: document.getElementById("specBadge"),
    speakerForm: document.getElementById("speakerForm"),
    speakerInput: document.getElementById("speakerInput"),
    speakersList: document.getElementById("speakersList"),
    languageSelect: document.getElementById("languageSelect"),
    taskSelect: document.getElementById("taskSelect"),
    exportBtn: document.getElementById("exportBtn"),

    progressLabel: document.getElementById("progressLabel"),
    progressPct: document.getElementById("progressPct"),
    progressFill: document.getElementById("progressFill"),
    statRecorded: document.getElementById("statRecorded"),
    statPending: document.getElementById("statPending"),
    statSkipped: document.getElementById("statSkipped"),
    statAlerts: document.getElementById("statAlerts"),
    statDuration: document.getElementById("statDuration"),

    phraseIdBadge: document.getElementById("phraseIdBadge"),
    categoryPill: document.getElementById("categoryPill"),
    statusPill: document.getElementById("statusPill"),
    toggleEditBtn: document.getElementById("toggleEditBtn"),
    promptText: document.getElementById("promptText"),
    promptEditBox: document.getElementById("promptEditBox"),
    promptEditInput: document.getElementById("promptEditInput"),
    resetEditBtn: document.getElementById("resetEditBtn"),

    windowReadout: document.getElementById("windowReadout"),
    windowFill: document.getElementById("windowFill"),
    vuReadout: document.getElementById("vuReadout"),
    vuFill: document.getElementById("vuFill"),

    recordBtn: document.getElementById("recordBtn"),
    recordBtnLabel: document.getElementById("recordBtnLabel"),
    prevBtn: document.getElementById("prevBtn"),
    skipBtn: document.getElementById("skipBtn"),
    nextBtn: document.getElementById("nextBtn"),

    previewTitle: document.getElementById("previewTitle"),
    previewSubtitle: document.getElementById("previewSubtitle"),
    warningBanner: document.getElementById("warningBanner"),
    waveformCanvas: document.getElementById("waveformCanvas"),
    audioPlayer: document.getElementById("audioPlayer"),
    mDuration: document.getElementById("mDuration"),
    mSamples: document.getElementById("mSamples"),
    mPeak: document.getElementById("mPeak"),
    mRms: document.getElementById("mRms"),
    mFormat: document.getElementById("mFormat"),
    unsavedActions: document.getElementById("unsavedActions"),
    savedActions: document.getElementById("savedActions"),
    saveNextBtn: document.getElementById("saveNextBtn"),
    playDraftBtn: document.getElementById("playDraftBtn"),
    discardDraftBtn: document.getElementById("discardDraftBtn"),
    playSavedBtn: document.getElementById("playSavedBtn"),
    rerecordBtn: document.getElementById("rerecordBtn"),
    deleteSavedBtn: document.getElementById("deleteSavedBtn"),

    micSelect: document.getElementById("micSelect"),
    refreshMicsBtn: document.getElementById("refreshMicsBtn"),
    testMicBtn: document.getElementById("testMicBtn"),
    captureModeSelect: document.getElementById("captureModeSelect"),
    padTo4sCheck: document.getElementById("padTo4sCheck"),
    rawMicCheck: document.getElementById("rawMicCheck"),

    toggleAddPhraseBtn: document.getElementById("toggleAddPhraseBtn"),
    addPhraseForm: document.getElementById("addPhraseForm"),
    newPhraseText: document.getElementById("newPhraseText"),
    newPhraseCatSelect: document.getElementById("newPhraseCatSelect"),
    newPhraseCustomCat: document.getElementById("newPhraseCustomCat"),
    searchPhrasesInput: document.getElementById("searchPhrasesInput"),
    filterTabs: Array.from(document.querySelectorAll(".filter-tab")),
    phraseList: document.getElementById("phraseList"),

    toast: document.getElementById("toast"),
  };

  function showToast(msg, kind = "ok") {
    els.toast.textContent = msg;
    els.toast.className = `toast ${kind}`;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      els.toast.classList.add("hidden");
    }, 3800);
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, options);
    let data = {};
    try {
      data = await resp.json();
    } catch (_) {
      data = {};
    }
    if (!resp.ok) {
      throw new Error(data.error || `Error HTTP ${resp.status}`);
    }
    return data;
  }

  function currentPhrase() {
    if (!state.phrases.length) return null;
    const idx = Math.max(0, Math.min(state.currentIndex, state.phrases.length - 1));
    return state.phrases[idx] || null;
  }

  function categoryClass(cat) {
    const c = (cat || "").trim().toLowerCase();
    if (c === "presente") return "cat-presente";
    if (c === "pasado") return "cat-pasado";
    if (c === "futuro") return "cat-futuro";
    return "cat-other";
  }

  function revokeDraftUrl() {
    if (state.draftUrl) {
      URL.revokeObjectURL(state.draftUrl);
      state.draftUrl = null;
    }
  }

  function clearDraft() {
    state.draft = null;
    revokeDraftUrl();
  }

  function restorePreferences() {
    const savedSpeaker = localStorage.getItem(LS_KEYS.speaker) || "";
    const savedLang = localStorage.getItem(LS_KEYS.language) || "es";
    const savedTask = localStorage.getItem(LS_KEYS.task) || "transcribe";
    const savedMode = localStorage.getItem(LS_KEYS.captureMode) || "free";
    const savedPad = localStorage.getItem(LS_KEYS.padTo4s) === "1";
    const savedRaw = localStorage.getItem(LS_KEYS.rawMic);

    els.speakerInput.value = savedSpeaker;
    els.languageSelect.value = savedLang;
    els.taskSelect.value = savedTask;
    els.captureModeSelect.value = savedMode;
    els.padTo4sCheck.checked = savedPad;
    els.rawMicCheck.checked = savedRaw === null ? true : savedRaw === "1";
  }

  function savePreferences() {
    localStorage.setItem(LS_KEYS.speaker, state.speakerId);
    localStorage.setItem(LS_KEYS.language, els.languageSelect.value);
    localStorage.setItem(LS_KEYS.task, els.taskSelect.value);
    localStorage.setItem(LS_KEYS.captureMode, els.captureModeSelect.value);
    localStorage.setItem(LS_KEYS.padTo4s, els.padTo4sCheck.checked ? "1" : "0");
    localStorage.setItem(LS_KEYS.rawMic, els.rawMicCheck.checked ? "1" : "0");
    if (els.micSelect.value) {
      localStorage.setItem(LS_KEYS.micId, els.micSelect.value);
    }
  }

  async function refreshMicrophones() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
    try {
      const devices = await navigator.mediaDevices.enumerateDevices();
      const inputs = devices.filter((d) => d.kind === "audioinput");
      const preferred = els.micSelect.value || localStorage.getItem(LS_KEYS.micId) || "";
      els.micSelect.innerHTML = '<option value="">Micrófono predeterminado del sistema</option>';
      inputs.forEach((dev, i) => {
        const opt = document.createElement("option");
        opt.value = dev.deviceId;
        opt.textContent = dev.label || `Micrófono ${i + 1}`;
        els.micSelect.appendChild(opt);
      });
      if (preferred && inputs.some((d) => d.deviceId === preferred)) {
        els.micSelect.value = preferred;
      }
    } catch (_) {
      // Silenciar si el navegador restringe enumerateDevices antes del permiso.
    }
  }

  function populateSpeakersDatalist() {
    els.speakersList.innerHTML = "";
    for (const sp of state.speakers) {
      const opt = document.createElement("option");
      opt.value = sp;
      els.speakersList.appendChild(opt);
    }
  }

  async function loadState(speakerId, jumpToPending = false) {
    const query = speakerId ? `?speaker_id=${encodeURIComponent(speakerId)}` : "";
    const data = await apiJson(`/api/state${query}`);
    state.speakerId = data.speaker_id || "";
    state.speakers = data.speakers || [];
    state.phrases = data.phrases || [];
    state.stats = data.stats || state.stats;

    if (state.speakerId) {
      els.speakerInput.value = state.speakerId;
    }
    savePreferences();
    populateSpeakersDatalist();

    if (jumpToPending && data.next_pending_index !== null && data.next_pending_index !== undefined) {
      state.currentIndex = data.next_pending_index;
    } else if (state.currentIndex >= state.phrases.length) {
      state.currentIndex = Math.max(0, state.phrases.length - 1);
    }

    renderAll();
  }

  function renderStats() {
    const s = state.stats;
    const total = s.total || 0;
    const pct = total > 0 ? Math.round((s.recorded / total) * 100) : 0;

    els.progressLabel.textContent = state.speakerId
      ? `Hablante: ${state.speakerId} · ${s.recorded} de ${total} frases grabadas`
      : "Ingresa un ID de hablante para empezar a grabar";
    els.progressPct.textContent = `${pct}%`;
    els.progressFill.style.width = `${pct}%`;

    els.statRecorded.textContent = String(s.recorded || 0);
    els.statPending.textContent = String(s.pending || 0);
    els.statSkipped.textContent = String(s.skipped || 0);
    els.statAlerts.textContent = String((s.exceeds_4s_count || 0) + (s.clipped_count || 0));
    els.statDuration.textContent = `${Number(s.total_duration_s || 0).toFixed(1)} s`;

    els.exportBtn.disabled = !state.speakerId || (s.recorded || 0) === 0;
  }

  function drawWaveformFromSamples(samplesInt16, rawNumSamples) {
    const canvas = els.waveformCanvas;
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    const mid = h / 2;

    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#0b0f17";
    ctx.fillRect(0, 0, w, h);

    // Línea central
    ctx.strokeStyle = "#1e293b";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, mid);
    ctx.lineTo(w, mid);
    ctx.stroke();

    if (!samplesInt16 || !samplesInt16.length) {
      ctx.fillStyle = "#64748b";
      ctx.font = "13px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Sin forma de onda disponible", w / 2, mid + 4);
      return;
    }

    const total = samplesInt16.length;
    const step = Math.max(1, Math.floor(total / w));
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = 1.25;
    ctx.beginPath();

    for (let x = 0; x < w; x++) {
      const start = Math.floor((x / w) * total);
      const end = Math.min(total, start + step);
      let minV = 0;
      let maxV = 0;
      for (let i = start; i < end; i++) {
        const v = samplesInt16[i] / 32768;
        if (v < minV) minV = v;
        if (v > maxV) maxV = v;
      }
      const yTop = mid - maxV * (mid - 6);
      const yBot = mid - minV * (mid - 6);
      ctx.moveTo(x + 0.5, yTop);
      ctx.lineTo(x + 0.5, Math.max(yTop + 1, yBot));
    }
    ctx.stroke();

    // Marcador de límite 4.0 s (64,000 muestras) si excede
    if ((rawNumSamples || total) > CLIP_SAMPLES) {
      const cutX = Math.round((CLIP_SAMPLES / total) * w);
      ctx.save();
      ctx.strokeStyle = "#ef4444";
      ctx.lineWidth = 2;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(cutX, 0);
      ctx.lineTo(cutX, h);
      ctx.stroke();
      ctx.fillStyle = "#fca5a5";
      ctx.font = "bold 11px monospace";
      ctx.textAlign = cutX > w - 80 ? "right" : "left";
      ctx.fillText("4.0 s (64k)", cutX > w - 80 ? cutX - 6 : cutX + 6, 15);
      ctx.restore();
    }
  }

  function updateWindowMeter(numSamples) {
    const secs = numSamples / TARGET_SR;
    const pct = Math.min(100, (numSamples / CLIP_SAMPLES) * 100);
    els.windowReadout.textContent = `${secs.toFixed(2)} s / 4.00 s · ${numSamples.toLocaleString("en-US")} / 64,000 muestras`;
    els.windowFill.style.width = `${pct}%`;
    els.windowFill.classList.remove("warn", "over");
    if (numSamples > CLIP_SAMPLES) {
      els.windowFill.classList.add("over");
    } else if (secs >= 3.5) {
      els.windowFill.classList.add("warn");
    }
  }

  function updateVuMeter(dbfs) {
    const clamped = Math.max(-60, Math.min(0, dbfs));
    const pct = ((clamped + 60) / 60) * 100;
    els.vuFill.style.width = `${pct.toFixed(1)}%`;
    els.vuReadout.textContent = `${dbfs.toFixed(1)} dBFS`;
  }

  function buildWarnings(metrics) {
    const warnings = [];
    if (metrics.exceeds_4s) {
      warnings.push(
        `Excede los 4.0 s (${metrics.raw_duration_s.toFixed(2)} s, ${metrics.raw_num_samples.toLocaleString("en-US")} muestras > 64,000). Regraba más corto o ajusta la frase.`
      );
    }
    if (metrics.clipped || metrics.peak_dbfs >= CLIP_WARN_DBFS) {
      warnings.push(`Saturación / clipping detectado (pico ${metrics.peak_dbfs.toFixed(1)} dBFS). Aléjate un poco del micrófono.`);
    }
    if (metrics.peak_dbfs < QUIET_WARN_DBFS) {
      warnings.push(`Señal muy baja (pico ${metrics.peak_dbfs.toFixed(1)} dBFS < -30 dBFS). Acércate al micrófono o sube la ganancia.`);
    }
    return warnings;
  }

  async function loadSavedWaveform(url) {
    try {
      const resp = await fetch(url, { cache: "no-store" });
      if (!resp.ok) return;
      const buf = await resp.arrayBuffer();
      if (buf.byteLength <= 44) return;
      const pcm = new Int16Array(buf, 44);
      drawWaveformFromSamples(pcm, pcm.length);
    } catch (_) {
      drawWaveformFromSamples(null, 0);
    }
  }

  function renderCurrentPromptAndPreview() {
    const p = currentPhrase();
    if (!p) {
      els.phraseIdBadge.textContent = "—";
      els.categoryPill.classList.add("hidden");
      els.statusPill.textContent = "Sin frases";
      els.promptText.textContent = "No hay frases cargadas en phrases.txt.";
      els.recordBtn.disabled = true;
      els.skipBtn.disabled = true;
      els.prevBtn.disabled = true;
      els.nextBtn.disabled = true;
      return;
    }

    const hasDraftForPhrase = Boolean(state.draft && state.draft.phraseId === p.phrase_id);
    const edited = state.editedTextByPhrase[p.phrase_id];
    const displayText = edited !== undefined ? edited : (p.recording ? p.recording.transcription : p.text);

    els.phraseIdBadge.textContent = p.phrase_id;
    if (p.category) {
      els.categoryPill.textContent = p.category;
      els.categoryPill.className = `category-pill ${categoryClass(p.category)}`;
    } else {
      els.categoryPill.classList.add("hidden");
    }

    if (hasDraftForPhrase) {
      els.statusPill.textContent = "Toma sin guardar";
      els.statusPill.className = "status-pill status-draft";
    } else if (p.status === "recorded") {
      els.statusPill.textContent = "Grabada";
      els.statusPill.className = "status-pill status-recorded";
    } else if (p.status === "skipped") {
      els.statusPill.textContent = "Saltada";
      els.statusPill.className = "status-pill status-skipped";
    } else {
      els.statusPill.textContent = "Pendiente";
      els.statusPill.className = "status-pill status-pending";
    }

    els.promptText.textContent = displayText;
    els.promptEditInput.value = displayText;

    els.recordBtn.disabled = state.isSaving || state.isStarting;
    els.rerecordBtn.disabled = state.isSaving || state.isStarting || state.isRecording;
    els.prevBtn.disabled = state.isRecording || state.isStarting || state.currentIndex <= 0;
    els.nextBtn.disabled = state.isRecording || state.isStarting || state.currentIndex >= state.phrases.length - 1;
    els.skipBtn.disabled = state.isRecording || state.isStarting || state.isSaving || p.status === "recorded";
    els.testMicBtn.disabled = state.isRecording || state.isStarting;
    els.skipBtn.textContent = p.status === "skipped" ? "Quitar salto [S]" : "Saltar [S]";

    // Render preview panel
    if (hasDraftForPhrase) {
      const m = state.draft.metrics;
      els.previewTitle.textContent = "Toma lista para revisar";
      els.previewSubtitle.textContent = `Frase ${p.phrase_id} · Aún no guardada en disco`;
      updateWindowMeter(m.raw_num_samples);
      drawWaveformFromSamples(state.draft.pcm16, m.raw_num_samples);
      els.audioPlayer.src = state.draftUrl;

      els.mDuration.textContent = `${m.raw_duration_s.toFixed(2)} s`;
      els.mSamples.textContent = m.raw_num_samples.toLocaleString("en-US");
      els.mPeak.textContent = `${m.peak_dbfs.toFixed(1)} dBFS`;
      els.mRms.textContent = `${m.rms_dbfs.toFixed(1)} dBFS`;

      const warnings = buildWarnings(m);
      if (warnings.length) {
        els.warningBanner.textContent = warnings.join(" ");
        els.warningBanner.classList.remove("hidden");
      } else {
        els.warningBanner.classList.add("hidden");
      }

      els.unsavedActions.classList.remove("hidden");
      els.savedActions.classList.add("hidden");
      els.saveNextBtn.disabled = state.isSaving;
      return;
    }

    if (p.recording) {
      const rec = p.recording;
      const filename = rec.file_name.split("/").pop();
      const audioUrl = `/api/audio/${encodeURIComponent(state.speakerId)}/${encodeURIComponent(filename)}?t=${Date.now()}`;
      els.previewTitle.textContent = "Grabación guardada";
      els.previewSubtitle.textContent = `${rec.file_name} · ${rec.created_at}`;
      updateWindowMeter(rec.raw_num_samples);
      els.audioPlayer.src = audioUrl;
      loadSavedWaveform(audioUrl);

      els.mDuration.textContent = rec.padded_to_4s
        ? `${Number(rec.raw_duration_s).toFixed(2)} s (pad 4.00 s)`
        : `${Number(rec.duration_s).toFixed(2)} s`;
      els.mSamples.textContent = rec.padded_to_4s
        ? `${rec.raw_num_samples.toLocaleString("en-US")} → ${rec.num_samples.toLocaleString("en-US")}`
        : rec.num_samples.toLocaleString("en-US");
      els.mPeak.textContent = `${Number(rec.peak_dbfs).toFixed(1)} dBFS`;
      els.mRms.textContent = `${Number(rec.rms_dbfs).toFixed(1)} dBFS`;

      const warnings = buildWarnings(rec);
      if (warnings.length) {
        els.warningBanner.textContent = warnings.join(" ");
        els.warningBanner.classList.remove("hidden");
      } else {
        els.warningBanner.classList.add("hidden");
      }

      els.unsavedActions.classList.add("hidden");
      els.savedActions.classList.remove("hidden");
      return;
    }

    // Sin toma ni grabación
    els.previewTitle.textContent = "Toma de audio";
    els.previewSubtitle.textContent = p.status === "skipped" ? "Frase marcada como saltada" : "Presiona Espacio para grabar";
    if (!state.isRecording) {
      updateWindowMeter(0);
    }
    drawWaveformFromSamples(null, 0);
    els.audioPlayer.removeAttribute("src");
    els.audioPlayer.load();
    els.mDuration.textContent = "—";
    els.mSamples.textContent = "—";
    els.mPeak.textContent = "—";
    els.mRms.textContent = "—";
    els.warningBanner.classList.add("hidden");
    els.unsavedActions.classList.add("hidden");
    els.savedActions.classList.add("hidden");
  }

  function renderPhraseList(scrollActive = false) {
    const q = state.search.trim().toLowerCase();
    const filter = state.filter;
    els.phraseList.innerHTML = "";
    let activeBtn = null;

    const filtered = state.phrases.filter((p) => {
      if (filter === "pending" && p.status !== "pending") return false;
      if (filter === "recorded" && p.status !== "recorded") return false;
      if (filter === "skipped" && p.status !== "skipped") return false;
      if (filter === "alerts") {
        if (!p.recording || (!p.recording.exceeds_4s && !p.recording.clipped)) return false;
      }
      if (q) {
        const hay = `${p.phrase_id} ${p.category} ${p.text}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (!filtered.length) {
      const empty = document.createElement("li");
      empty.className = "hint-text";
      empty.style.padding = "0.6rem";
      empty.textContent = "No hay frases que coincidan con el filtro.";
      els.phraseList.appendChild(empty);
      return;
    }

    for (const p of filtered) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      const isActive = p.index === state.currentIndex;
      btn.className = `phrase-item${isActive ? " active" : ""}`;
      if (isActive) {
        btn.setAttribute("aria-current", "true");
        activeBtn = btn;
      }
      btn.addEventListener("click", () => selectPhraseIndex(p.index));

      const top = document.createElement("div");
      top.className = "phrase-item-top";

      const left = document.createElement("div");
      left.className = "phrase-item-left";

      const dot = document.createElement("span");
      dot.className = `status-dot dot-${p.status}`;
      left.appendChild(dot);

      const idSpan = document.createElement("span");
      idSpan.className = "phrase-item-id";
      idSpan.textContent = p.phrase_id;
      left.appendChild(idSpan);

      if (p.category) {
        const catSpan = document.createElement("span");
        catSpan.className = `category-pill ${categoryClass(p.category)}`;
        catSpan.textContent = p.category;
        left.appendChild(catSpan);
      }

      const badges = document.createElement("div");
      badges.className = "phrase-item-badges";
      if (p.recording) {
        if (p.recording.exceeds_4s) {
          const w = document.createElement("span");
          w.className = "warn-tag";
          w.textContent = ">4s";
          badges.appendChild(w);
        }
        if (p.recording.clipped) {
          const c = document.createElement("span");
          c.className = "warn-tag";
          c.textContent = "CLIP";
          badges.appendChild(c);
        }
        const dur = document.createElement("span");
        dur.className = "dur-tag";
        dur.textContent = `${Number(p.recording.raw_duration_s).toFixed(1)}s`;
        badges.appendChild(dur);
      }

      top.appendChild(left);
      top.appendChild(badges);

      const txt = document.createElement("div");
      txt.className = "phrase-item-text";
      const itemText = p.recording ? p.recording.transcription : p.text;
      txt.textContent = itemText;
      btn.title = itemText;

      btn.appendChild(top);
      btn.appendChild(txt);
      li.appendChild(btn);
      els.phraseList.appendChild(li);
    }

    if (scrollActive && activeBtn) {
      const list = els.phraseList;
      const listRect = list.getBoundingClientRect();
      const btnRect = activeBtn.getBoundingClientRect();
      if (btnRect.top < listRect.top) {
        list.scrollTop += btnRect.top - listRect.top - 6;
      } else if (btnRect.bottom > listRect.bottom) {
        list.scrollTop += btnRect.bottom - listRect.bottom + 6;
      }
    }
  }

  function renderAll(scrollActive = true) {
    renderStats();
    renderCurrentPromptAndPreview();
    renderPhraseList(scrollActive);
  }

  function selectPhraseIndex(idx) {
    if (state.isRecording || state.isStarting) return;
    clearDraft();
    state.currentIndex = Math.max(0, Math.min(idx, state.phrases.length - 1));
    renderCurrentPromptAndPreview();
    renderPhraseList(true);
  }

  function computeFloatStats(chunk) {
    let peak = 0;
    let sumSq = 0;
    for (let i = 0; i < chunk.length; i++) {
      const v = chunk[i];
      const av = Math.abs(v);
      if (av > peak) peak = av;
      sumSq += v * v;
    }
    const rms = Math.sqrt(sumSq / Math.max(1, chunk.length));
    return {
      peakDbfs: peak > 0 ? 20 * Math.log10(peak) : -96.0,
      rmsDbfs: rms > 0 ? 20 * Math.log10(rms) : -96.0,
    };
  }

  function stopStreamTracks(stream) {
    if (!stream) return;
    for (const t of stream.getTracks()) {
      try { t.stop(); } catch (_) {}
    }
  }

  async function openAudioPipeline() {
    await closeAudioPipeline();
    const token = ++state.pipelineToken;

    const rawMic = els.rawMicCheck.checked;
    const deviceId = els.micSelect.value;
    const baseAudio = {
      channelCount: { ideal: 1 },
      echoCancellation: !rawMic,
      noiseSuppression: !rawMic,
      autoGainControl: !rawMic,
    };

    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: deviceId ? { ...baseAudio, deviceId: { exact: deviceId } } : baseAudio,
      });
    } catch (err) {
      if (deviceId) {
        stream = await navigator.mediaDevices.getUserMedia({ audio: baseAudio });
      } else {
        throw err;
      }
    }

    if (token !== state.pipelineToken) {
      stopStreamTracks(stream);
      return false;
    }

    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    const ctx = new AudioCtx();
    if (ctx.state === "suspended") {
      await ctx.resume();
    }

    if (token !== state.pipelineToken) {
      try { await ctx.close(); } catch (_) {}
      stopStreamTracks(stream);
      return false;
    }

    const actualSampleRate = ctx.sampleRate;
    const source = ctx.createMediaStreamSource(stream);
    const silentGain = ctx.createGain();
    silentGain.gain.value = 0;

    let captureNode;
    const handleChunk = (floatChunk) => {
      if (token !== state.pipelineToken) return;

      const stats = computeFloatStats(floatChunk);
      state.livePeakDbfs = stats.peakDbfs;
      state.liveRmsDbfs = stats.rmsDbfs;

      if (!state.isRecording) return;

      const mode = els.captureModeSelect.value;
      if (mode === "fixed4s") {
        const maxInputSamples = Math.round(CLIP_SECONDS * actualSampleRate);
        const remaining = maxInputSamples - state.capturedInputSamples;
        if (remaining <= 0) {
          stopRecording();
          return;
        }
        const slice = floatChunk.length > remaining ? floatChunk.subarray(0, remaining) : floatChunk;
        state.recordedChunks.push(new Float32Array(slice));
        state.capturedInputSamples += slice.length;
        if (state.capturedInputSamples >= maxInputSamples) {
          stopRecording();
        }
      } else {
        state.recordedChunks.push(new Float32Array(floatChunk));
        state.capturedInputSamples += floatChunk.length;
      }
    };

    if (ctx.audioWorklet) {
      try {
        await ctx.audioWorklet.addModule("/static/recorder-worklet.js");
        if (token !== state.pipelineToken) {
          try { await ctx.close(); } catch (_) {}
          stopStreamTracks(stream);
          return false;
        }
        const worklet = new AudioWorkletNode(ctx, "mono-pcm-processor", {
          numberOfInputs: 1,
          numberOfOutputs: 1,
          channelCount: 1,
        });
        worklet.port.onmessage = (ev) => {
          if (ev.data && ev.data.length) handleChunk(ev.data);
        };
        captureNode = worklet;
      } catch (_) {
        if (token !== state.pipelineToken) {
          try { await ctx.close(); } catch (_) {}
          stopStreamTracks(stream);
          return false;
        }
        captureNode = null;
      }
    }

    if (!captureNode) {
      const scriptNode = ctx.createScriptProcessor(4096, 1, 1);
      scriptNode.onaudioprocess = (ev) => {
        const ch0 = ev.inputBuffer.getChannelData(0);
        handleChunk(new Float32Array(ch0));
      };
      captureNode = scriptNode;
    }

    state.mediaStream = stream;
    state.audioCtx = ctx;
    state.inputSampleRate = actualSampleRate;
    state.sourceNode = source;
    state.captureNode = captureNode;
    state.silentGain = silentGain;

    source.connect(captureNode);
    captureNode.connect(silentGain);
    silentGain.connect(ctx.destination);

    await refreshMicrophones();
    return token === state.pipelineToken;
  }

  async function closeAudioPipeline() {
    state.pipelineToken += 1;
    cancelAnimationFrame(state.rafId);
    state.rafId = null;

    if (state.captureNode) {
      try {
        if (state.captureNode.port) state.captureNode.port.onmessage = null;
        state.captureNode.onaudioprocess = null;
        state.captureNode.disconnect();
      } catch (_) {}
      state.captureNode = null;
    }
    if (state.sourceNode) {
      try { state.sourceNode.disconnect(); } catch (_) {}
      state.sourceNode = null;
    }
    if (state.silentGain) {
      try { state.silentGain.disconnect(); } catch (_) {}
      state.silentGain = null;
    }
    if (state.mediaStream) {
      stopStreamTracks(state.mediaStream);
      state.mediaStream = null;
    }
    if (state.audioCtx) {
      try { await state.audioCtx.close(); } catch (_) {}
      state.audioCtx = null;
    }
    updateVuMeter(-96.0);
  }

  function startMeterLoop() {
    cancelAnimationFrame(state.rafId);
    const tick = () => {
      updateVuMeter(state.livePeakDbfs);
      if (state.isRecording) {
        const estSamples = Math.round((state.capturedInputSamples / state.inputSampleRate) * TARGET_SR);
        updateWindowMeter(estSamples);
      }
      if (state.isRecording || state.isMonitoring) {
        state.rafId = requestAnimationFrame(tick);
      }
    };
    state.rafId = requestAnimationFrame(tick);
  }

  function concatFloat32(chunks, totalLen) {
    const out = new Float32Array(totalLen);
    let offset = 0;
    for (const c of chunks) {
      out.set(c, offset);
      offset += c.length;
    }
    return out;
  }

  function linearResample(samples, srcRate, targetLen) {
    if (samples.length === targetLen) return samples;
    const out = new Float32Array(targetLen);
    const ratio = srcRate / TARGET_SR;
    for (let i = 0; i < targetLen; i++) {
      const pos = i * ratio;
      const idx = Math.floor(pos);
      const frac = pos - idx;
      const s0 = samples[Math.min(idx, samples.length - 1)];
      const s1 = samples[Math.min(idx + 1, samples.length - 1)];
      out[i] = s0 + (s1 - s0) * frac;
    }
    return out;
  }

  async function resampleTo16k(samples, srcRate, forceExact64k) {
    const targetLen = forceExact64k
      ? CLIP_SAMPLES
      : Math.max(1, Math.round((samples.length / srcRate) * TARGET_SR));

    if (srcRate === TARGET_SR) {
      if (samples.length === targetLen) return samples;
      const out = new Float32Array(targetLen);
      out.set(samples.subarray(0, Math.min(samples.length, targetLen)));
      return out;
    }

    try {
      const OfflineCtx = window.OfflineAudioContext || window.webkitOfflineAudioContext;
      const offline = new OfflineCtx(1, targetLen, TARGET_SR);
      const buffer = offline.createBuffer(1, samples.length, srcRate);
      buffer.copyToChannel(samples, 0);
      const srcNode = offline.createBufferSource();
      srcNode.buffer = buffer;
      srcNode.connect(offline.destination);
      srcNode.start(0);
      const rendered = await offline.startRendering();
      return rendered.getChannelData(0);
    } catch (_) {
      return linearResample(samples, srcRate, targetLen);
    }
  }

  function floatToInt16(floatSamples) {
    const pcm = new Int16Array(floatSamples.length);
    for (let i = 0; i < floatSamples.length; i++) {
      const clamped = Math.max(-1, Math.min(1, floatSamples[i]));
      const scaled = clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
      pcm[i] = Math.max(-32768, Math.min(32767, scaled));
    }
    return pcm;
  }

  function encodeWavFromInt16(pcm16) {
    const dataBytes = pcm16.length * 2;
    const buf = new ArrayBuffer(44 + dataBytes);
    const view = new DataView(buf);

    const writeAscii = (offset, str) => {
      for (let i = 0; i < str.length; i++) {
        view.setUint8(offset + i, str.charCodeAt(i));
      }
    };

    writeAscii(0, "RIFF");
    view.setUint32(4, 36 + dataBytes, true);
    writeAscii(8, "WAVE");
    writeAscii(12, "fmt ");
    view.setUint32(16, 16, true); // Subchunk1Size PCM
    view.setUint16(20, 1, true); // AudioFormat PCM
    view.setUint16(22, 1, true); // Mono
    view.setUint32(24, TARGET_SR, true);
    view.setUint32(28, TARGET_SR * 2, true); // ByteRate
    view.setUint16(32, 2, true); // BlockAlign
    view.setUint16(34, 16, true); // BitsPerSample
    writeAscii(36, "data");
    view.setUint32(40, dataBytes, true);

    let offset = 44;
    for (let i = 0; i < pcm16.length; i++) {
      view.setInt16(offset, pcm16[i], true);
      offset += 2;
    }
    return buf;
  }

  function computePcmMetrics(pcm16) {
    let peak = 0;
    let sumSq = 0;
    for (let i = 0; i < pcm16.length; i++) {
      const s = pcm16[i];
      const absS = Math.abs(s);
      if (absS > peak) peak = absS;
      sumSq += s * s;
    }
    const rms = Math.sqrt(sumSq / Math.max(1, pcm16.length));
    const peakDbfs = peak > 0 ? 20 * Math.log10(peak / 32768) : -96.0;
    const rmsDbfs = rms > 0 ? 20 * Math.log10(rms / 32768) : -96.0;
    return {
      raw_num_samples: pcm16.length,
      raw_duration_s: pcm16.length / TARGET_SR,
      peak_int16: peak,
      peak_dbfs: peakDbfs,
      rms_int16: rms,
      rms_dbfs: rmsDbfs,
      exceeds_4s: pcm16.length > CLIP_SAMPLES ? 1 : 0,
      clipped: peak >= 32700 ? 1 : 0,
    };
  }

  function arrayBufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    const chunkSize = 8192;
    const parts = [];
    for (let i = 0; i < bytes.length; i += chunkSize) {
      parts.push(String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize)));
    }
    return btoa(parts.join(""));
  }

  async function startRecording() {
    if (state.isRecording || state.isStarting || state.isSaving) return;
    if (!state.speakerId) {
      showToast("Primero ingresa y carga un ID de hablante (ej. jhan).", "warn");
      els.speakerInput.focus();
      return;
    }
    const p = currentPhrase();
    if (!p) return;

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      showToast("Tu navegador no permite capturar micrófono en este contexto.", "err");
      return;
    }

    state.isStarting = true;
    els.recordBtn.disabled = true;
    els.recordBtnLabel.textContent = "Iniciando mic...";
    els.testMicBtn.disabled = true;

    try {
      if (state.isMonitoring) {
        state.isMonitoring = false;
        els.testMicBtn.textContent = "Probar mic";
        await closeAudioPipeline();
      }
      clearDraft();
      state.recordedChunks = [];
      state.capturedInputSamples = 0;
      state.livePeakDbfs = -96.0;

      const opened = await openAudioPipeline();
      if (!opened) {
        els.recordBtnLabel.textContent = "Grabar [Espacio]";
        return;
      }

      state.isRecording = true;
      els.recordBtn.classList.add("recording");
      els.recordBtnLabel.textContent = "Detener [Espacio]";
      renderCurrentPromptAndPreview();
      startMeterLoop();
    } catch (err) {
      await closeAudioPipeline();
      els.recordBtnLabel.textContent = "Grabar [Espacio]";
      showToast(`No se pudo acceder al micrófono: ${err.message || err}`, "err");
    } finally {
      state.isStarting = false;
      if (!state.isRecording) {
        renderCurrentPromptAndPreview();
      } else {
        els.recordBtn.disabled = state.isSaving;
        els.testMicBtn.disabled = true;
      }
    }
  }

  async function stopRecording() {
    if (!state.isRecording) return;
    state.isRecording = false;
    els.recordBtn.classList.remove("recording");
    els.recordBtnLabel.textContent = "Grabar [Espacio]";

    const chunks = state.recordedChunks;
    const totalInput = state.capturedInputSamples;
    const srcRate = state.inputSampleRate;
    state.recordedChunks = [];
    state.capturedInputSamples = 0;

    await closeAudioPipeline();

    const p = currentPhrase();
    if (!p) return;

    const rawSeconds = totalInput / srcRate;
    if (rawSeconds < MIN_RECORDING_SECONDS) {
      showToast("Grabación demasiado corta (< 0.15 s), descartada.", "warn");
      renderCurrentPromptAndPreview();
      return;
    }

    const rawFloat = concatFloat32(chunks, totalInput);
    const mode = els.captureModeSelect.value;
    const forceExact64k = mode === "fixed4s" && totalInput >= Math.round(CLIP_SECONDS * srcRate);
    const resampled = await resampleTo16k(rawFloat, srcRate, forceExact64k);
    const pcm16 = floatToInt16(resampled);
    const wavBuffer = encodeWavFromInt16(pcm16);
    const wavBlob = new Blob([wavBuffer], { type: "audio/wav" });
    const metrics = computePcmMetrics(pcm16);

    revokeDraftUrl();
    state.draftUrl = URL.createObjectURL(wavBlob);
    state.draft = {
      phraseId: p.phrase_id,
      wavBlob,
      wavBuffer,
      pcm16,
      metrics,
    };

    renderCurrentPromptAndPreview();
  }

  async function toggleMicMonitor() {
    if (state.isRecording || state.isStarting) return;
    if (state.isMonitoring) {
      state.isMonitoring = false;
      els.testMicBtn.textContent = "Probar mic";
      await closeAudioPipeline();
      return;
    }

    state.isStarting = true;
    els.testMicBtn.disabled = true;
    try {
      const opened = await openAudioPipeline();
      if (!opened) return;
      state.isMonitoring = true;
      els.testMicBtn.textContent = "Detener prueba";
      startMeterLoop();
    } catch (err) {
      await closeAudioPipeline();
      showToast(`No se pudo probar el micrófono: ${err.message || err}`, "err");
    } finally {
      state.isStarting = false;
      els.testMicBtn.disabled = state.isRecording;
      renderCurrentPromptAndPreview();
    }
  }

  async function saveDraftAndNext() {
    const p = currentPhrase();
    if (!p || !state.draft || state.draft.phraseId !== p.phrase_id || state.isSaving) return;

    const text = (state.editedTextByPhrase[p.phrase_id] ?? p.text).trim();
    if (!text) {
      showToast("La transcripción no puede estar vacía.", "warn");
      return;
    }

    state.isSaving = true;
    renderCurrentPromptAndPreview();
    try {
      const b64 = arrayBufferToBase64(state.draft.wavBuffer);
      await apiJson("/api/recordings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          speaker_id: state.speakerId,
          phrase_id: p.phrase_id,
          transcription: text,
          category: p.category || "",
          language: els.languageSelect.value,
          task: els.taskSelect.value,
          pad_to_4s: els.padTo4sCheck.checked,
          raw_mic_mode: els.rawMicCheck.checked,
          audio_wav_b64: b64,
        }),
      });

      clearDraft();
      await loadState(state.speakerId, false);

      // Avanzar a la siguiente frase pendiente tras la actual, o la siguiente en lista
      let nextIdx = state.phrases.findIndex((item) => item.index > p.index && item.status === "pending");
      if (nextIdx === -1) {
        nextIdx = state.phrases.findIndex((item) => item.status === "pending");
      }
      if (nextIdx === -1 && p.index + 1 < state.phrases.length) {
        nextIdx = p.index + 1;
      }
      if (nextIdx !== -1) {
        state.currentIndex = nextIdx;
      }
      renderAll();
      showToast(`Frase ${p.phrase_id} guardada correctamente.`, "ok");
    } catch (err) {
      showToast(`Error al guardar: ${err.message}`, "err");
    } finally {
      state.isSaving = false;
      renderCurrentPromptAndPreview();
    }
  }

  async function deleteSavedRecording() {
    const p = currentPhrase();
    if (!p || !p.recording || !state.speakerId || state.isSaving) return;

    state.isSaving = true;
    try {
      const url = `/api/recordings?speaker_id=${encodeURIComponent(state.speakerId)}&phrase_id=${encodeURIComponent(p.phrase_id)}`;
      await apiJson(url, { method: "DELETE" });
      await loadState(state.speakerId, false);
      showToast(`Grabación ${p.phrase_id} eliminada.`, "ok");
    } catch (err) {
      showToast(`No se pudo eliminar: ${err.message}`, "err");
    } finally {
      state.isSaving = false;
      renderCurrentPromptAndPreview();
    }
  }

  async function toggleSkipCurrent() {
    const p = currentPhrase();
    if (!p || state.isRecording || state.isStarting || state.isSaving) return;
    if (!state.speakerId) {
      showToast("Primero ingresa y carga un ID de hablante.", "warn");
      els.speakerInput.focus();
      return;
    }
    if (p.status === "recorded") {
      showToast("Esta frase ya está grabada. Elimínala primero si deseas saltarla.", "warn");
      return;
    }

    const skip = p.status !== "skipped";
    try {
      await apiJson("/api/skip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          speaker_id: state.speakerId,
          phrase_id: p.phrase_id,
          skip,
        }),
      });
      clearDraft();
      await loadState(state.speakerId, false);
      if (skip && state.currentIndex + 1 < state.phrases.length) {
        state.currentIndex += 1;
      }
      renderAll();
      showToast(skip ? `Frase ${p.phrase_id} marcada como saltada.` : `Salto quitado en ${p.phrase_id}.`, "ok");
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  function playCurrentAudio() {
    if (!els.audioPlayer.src) return;
    els.audioPlayer.currentTime = 0;
    els.audioPlayer.play().catch(() => {});
  }

  function bindEvents() {
    els.speakerForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const raw = els.speakerInput.value.trim();
      if (!raw) {
        showToast("Escribe un identificador de hablante (ej. jhan).", "warn");
        return;
      }
      try {
        clearDraft();
        await loadState(raw, true);
        showToast(`Hablante '${state.speakerId}' cargado.`, "ok");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    els.languageSelect.addEventListener("change", savePreferences);
    els.taskSelect.addEventListener("change", savePreferences);
    els.captureModeSelect.addEventListener("change", savePreferences);
    els.padTo4sCheck.addEventListener("change", savePreferences);
    els.rawMicCheck.addEventListener("change", savePreferences);
    els.micSelect.addEventListener("change", savePreferences);

    els.exportBtn.addEventListener("click", () => {
      if (!state.speakerId) return;
      window.location.href = `/api/export?speaker_id=${encodeURIComponent(state.speakerId)}`;
    });

    els.toggleEditBtn.addEventListener("click", () => {
      els.promptEditBox.classList.toggle("hidden");
      if (!els.promptEditBox.classList.contains("hidden")) {
        els.promptEditInput.focus();
      }
    });

    els.promptEditInput.addEventListener("input", () => {
      const p = currentPhrase();
      if (!p) return;
      state.editedTextByPhrase[p.phrase_id] = els.promptEditInput.value;
      els.promptText.textContent = els.promptEditInput.value || p.text;
    });

    els.resetEditBtn.addEventListener("click", () => {
      const p = currentPhrase();
      if (!p) return;
      delete state.editedTextByPhrase[p.phrase_id];
      els.promptEditInput.value = p.text;
      els.promptText.textContent = p.text;
    });

    els.recordBtn.addEventListener("click", () => {
      if (state.isRecording) stopRecording();
      else startRecording();
    });
    els.rerecordBtn.addEventListener("click", () => startRecording());

    els.prevBtn.addEventListener("click", () => selectPhraseIndex(state.currentIndex - 1));
    els.nextBtn.addEventListener("click", () => selectPhraseIndex(state.currentIndex + 1));
    els.skipBtn.addEventListener("click", toggleSkipCurrent);

    els.saveNextBtn.addEventListener("click", saveDraftAndNext);
    els.playDraftBtn.addEventListener("click", playCurrentAudio);
    els.playSavedBtn.addEventListener("click", playCurrentAudio);
    els.discardDraftBtn.addEventListener("click", () => {
      clearDraft();
      renderCurrentPromptAndPreview();
      showToast("Toma descartada.", "ok");
    });
    els.deleteSavedBtn.addEventListener("click", deleteSavedRecording);

    els.refreshMicsBtn.addEventListener("click", refreshMicrophones);
    els.testMicBtn.addEventListener("click", toggleMicMonitor);

    els.toggleAddPhraseBtn.addEventListener("click", () => {
      els.addPhraseForm.classList.toggle("hidden");
      if (!els.addPhraseForm.classList.contains("hidden")) {
        els.newPhraseText.focus();
      }
    });

    els.newPhraseCatSelect.addEventListener("change", () => {
      els.newPhraseCustomCat.classList.toggle("hidden", els.newPhraseCatSelect.value !== "custom");
    });

    els.addPhraseForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = els.newPhraseText.value.trim();
      const selCat = els.newPhraseCatSelect.value;
      const category = selCat === "custom" ? els.newPhraseCustomCat.value.trim() : selCat;
      if (!text) return;

      try {
        const res = await apiJson("/api/phrases", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, category }),
        });
        els.newPhraseText.value = "";
        els.newPhraseCustomCat.value = "";
        els.addPhraseForm.classList.add("hidden");
        await loadState(state.speakerId, false);
        state.currentIndex = res.phrase.index;
        renderAll();
        showToast(`Frase ${res.phrase.phrase_id} agregada a phrases.txt.`, "ok");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    els.searchPhrasesInput.addEventListener("input", () => {
      state.search = els.searchPhrasesInput.value;
      renderPhraseList(false);
    });

    for (const tab of els.filterTabs) {
      tab.addEventListener("click", () => {
        els.filterTabs.forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        state.filter = tab.dataset.filter || "all";
        renderPhraseList(false);
      });
    }

    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const target = e.target;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }

      if (e.code === "Space") {
        e.preventDefault();
        if (e.repeat) return;
        if (state.isRecording) stopRecording();
        else startRecording();
        return;
      }

      if (e.key === "Enter") {
        if (e.repeat) return;
        const p = currentPhrase();
        if (p && state.draft && state.draft.phraseId === p.phrase_id) {
          e.preventDefault();
          saveDraftAndNext();
        }
        return;
      }

      const key = e.key.toLowerCase();
      if (key === "r") {
        if (e.repeat) return;
        e.preventDefault();
        playCurrentAudio();
      } else if (key === "x") {
        if (e.repeat) return;
        if (state.draft) {
          e.preventDefault();
          clearDraft();
          renderCurrentPromptAndPreview();
          showToast("Toma descartada.", "ok");
        }
      } else if (key === "s") {
        if (e.repeat) return;
        e.preventDefault();
        toggleSkipCurrent();
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        selectPhraseIndex(state.currentIndex - 1);
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        selectPhraseIndex(state.currentIndex + 1);
      }
    });
  }

  function syncTopbarHeight() {
    const topbar = document.querySelector(".topbar");
    if (!topbar) return;
    const update = () => {
      const rect = topbar.getBoundingClientRect();
      document.documentElement.style.setProperty("--topbar-h", `${Math.ceil(rect.height)}px`);
    };
    update();
    if (typeof ResizeObserver !== "undefined") {
      const ro = new ResizeObserver(update);
      ro.observe(topbar);
    } else {
      window.addEventListener("resize", update);
    }
  }

  async function init() {
    syncTopbarHeight();
    restorePreferences();
    bindEvents();
    try {
      state.config = await apiJson("/api/config");
      els.specBadge.textContent = `${state.config.sample_rate / 1000} kHz · ${state.config.bit_depth}-bit PCM · Mono · ${state.config.clip_seconds.toFixed(1)} s`;
      await loadState(els.speakerInput.value.trim(), true);
      await refreshMicrophones();
    } catch (err) {
      showToast(`Error inicializando: ${err.message}`, "err");
    }
  }

  init();
})();
