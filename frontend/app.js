(() => {
  "use strict";
  const state = {
    datasets: [],
    health: null,
    indices: [],
    runtime: null,
    history: [],
    selectedFile: null,
    operationId: null,
    pollTimer: null,
    indexSort: { key: "index", direction: 1 },
  };
  const labels = {
    overview: "Ringkasan",
    datasets: "Dataset",
    indices: "Indeks Elasticsearch",
    history: "Riwayat ingestion",
    system: "Kesehatan sistem",
  };
  const statusLabels = {
    active: "Aktif",
    created: "Dibuat",
    validated: "Tervalidasi",
    ingesting: "Sedang ingestion",
    in_progress: "Perlu investigasi",
    needs_investigation: "Perlu investigasi",
    completed: "Selesai",
    failed: "Gagal",
    mapping_required: "Perlu pemetaan",
    queued: "Dalam antrean",
    running: "Sedang berjalan",
    stale: "Kedaluwarsa",
    not_observed: "Tidak teramati",
    ok: "Normal",
    green: "Hijau",
    yellow: "Kuning",
    red: "Merah",
    degraded: "Terbatas",
    unavailable: "Tidak tersedia",
    supported: "Didukung",
    partial: "Sebagian",
    unsupported: "Tidak didukung",
    not_audited: "Belum diaudit",
    not_attempted: "Belum dicoba",
    open: "Terbuka",
    close: "Tertutup",
  };
  const errorLabels = {
    local_host_required: "Dashboard hanya menerima koneksi lokal.",
    cross_origin_request: "Permintaan perubahan harus berasal dari halaman dashboard ini.",
    upload_too_large: "Ukuran CSV atau request melampaui batas unggahan.",
    ingestion_already_running: "Ingestion untuk dataset ini sedang berjalan atau mengantre.",
    ingestion_queue_full: "Antrean ingestion penuh. Coba lagi nanti.",
    concurrent_upload_limit: "Kapasitas unggahan bersamaan penuh. Coba lagi nanti.",
    csv_required: "Pilih file dengan ekstensi .csv.",
    invalid_mapping: "Pilihan pemetaan tidak valid.",
    manual_mapping_is_authoritative: "Pemetaan manual tersimpan tidak dapat diganti pada alur ini.",
    dataset_not_found: "Dataset tidak ditemukan.",
    elasticsearch_unavailable: "Metadata indeks Elasticsearch tidak tersedia.",
    operation_not_found: "Status job sementara tidak tersedia. Periksa riwayat ingestion; percobaan yang masih terbuka perlu investigasi.",
    metadata_inconsistent: "Status Elasticsearch dan metadata registry belum terkonfirmasi konsisten.",
    ingestion_state_ambiguous: "Percobaan ingestion masih terbuka dan status alias ambigu. Jangan ulangi; periksa riwayat ingestion lalu selesaikan secara manual.",
    worker_unavailable: "Worker ingestion lokal tidak tersedia.",
    dashboard_error: "Permintaan dashboard gagal.",
    invalid_content_length: "Panjang request unggahan tidak valid.",
    ingestion_failed: "Ingestion gagal. Periksa riwayat tersimpan.",
    sqlite_unavailable: "Registry SQLite tidak tersedia.",
    dataset_metadata_corrupt: "Metadata satu atau lebih dataset mengalami korupsi.",
  };
  const messageLabels = {
    "Elasticsearch cluster reports red health.": "Klaster Elasticsearch melaporkan status merah.",
    "Elasticsearch is unavailable.": "Elasticsearch tidak tersedia.",
    "SQLite registry is unavailable.": "Registry SQLite tidak tersedia.",
  };
  const $ = (selector) => document.querySelector(selector);
  const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[char]));
  const number = (value) => Number(value || 0).toLocaleString("id-ID");
  const date = (value) => {
    if (!value) return "—";
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? "—" : parsed.toLocaleString("id-ID");
  };
  const shortId = (value) => value ? `${value.slice(0, 12)}…` : "—";
  const statusText = (value) => statusLabels[value] || String(value || "Tidak diketahui");

  async function api(path, options = {}) {
    const response = await fetch(path, { cache: "no-store", ...options });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const code = body.detail?.code || body.code || "request_failed";
      const message = errorLabels[code] || body.detail?.error || body.error || `Permintaan gagal (${response.status})`;
      throw Object.assign(new Error(message), { code, status: response.status });
    }
    return body;
  }

  function notice(element, message, kind = "info") {
    element.textContent = message;
    element.className = `notice show ${kind}`;
  }
  function clearNotice(element) { element.textContent = ""; element.className = "notice"; }
  function statusClass(value) {
    return `status ${String(value || "").toLowerCase().replace(/[^a-z_ -]/g, "")}`;
  }
  function emptyRow(columns, message) {
    return `<tr><td colspan="${columns}" class="empty">${escapeHtml(message)}</td></tr>`;
  }

  function setView(view) {
    if (!labels[view]) return;
    document.querySelectorAll(".view").forEach((item) => item.classList.toggle("active", item.id === `view-${view}`));
    document.querySelectorAll(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.view === view));
    $("#section-label").textContent = labels[view];
  }

  function renderDatasets() {
    const activeId = $("#dataset-select").value;
    $("#dataset-select").innerHTML = state.datasets.length
      ? state.datasets.map((dataset) => `<option value="${escapeHtml(dataset.dataset_id)}">${escapeHtml(dataset.dataset_name)} · ${escapeHtml(statusText(dataset.status))}</option>`).join("")
      : '<option value="">Buat dataset untuk memulai</option>';
    if (state.datasets.some((dataset) => dataset.dataset_id === activeId)) $("#dataset-select").value = activeId;

    $("#history-dataset").innerHTML = `<option value="">Semua dataset</option>${state.datasets.map((dataset) => `<option value="${escapeHtml(dataset.dataset_id)}">${escapeHtml(dataset.dataset_name)}</option>`).join("")}`;
    $("#dataset-list").innerHTML = state.datasets.length ? state.datasets.slice(0, 6).map((dataset) => `
      <div class="dataset-item">
        <div><div class="dataset-name">${escapeHtml(dataset.dataset_name)}</div><div class="dataset-meta">${escapeHtml(shortId(dataset.dataset_id))} · ${number(dataset.document_count)} dokumen · ${escapeHtml(dataset.currency)}</div></div>
        <div class="dataset-side"><span class="${statusClass(dataset.status)}">${escapeHtml(statusText(dataset.status))}</span><span class="${statusClass(dataset.capability_status)}">${escapeHtml(statusText(dataset.capability_status || "not_audited"))}</span></div>
      </div>`).join("") : '<div class="empty">Belum ada dataset terdaftar.</div>';
    $("#datasets-table").innerHTML = state.datasets.length ? state.datasets.map((dataset) => `
      <tr><td>${escapeHtml(dataset.dataset_name)}</td><td class="mono">${escapeHtml(dataset.dataset_id)}</td><td><span class="${statusClass(dataset.status)}">${escapeHtml(statusText(dataset.status))}</span></td><td>${number(dataset.document_count)}</td><td>${escapeHtml(dataset.currency)}${dataset.allow_subunit ? " · pecahan" : ""}</td><td><span class="${statusClass(dataset.capability_status)}">${escapeHtml(statusText(dataset.capability_status || "not_audited"))}</span></td><td class="mono">${escapeHtml(dataset.active_alias || "—")}</td><td>${date(dataset.updated_at)}</td></tr>`).join("") : emptyRow(8, "Belum ada dataset terdaftar.");
  }

  function compareIndexRows(left, right, key) {
    let a = left[key];
    let b = right[key];
    if (key === "active_alias_targets") {
      a = (a || []).join(",");
      b = (b || []).join(",");
    }
    if (typeof a === "number" && typeof b === "number") return a - b;
    return String(a ?? "").localeCompare(String(b ?? ""), "id", { numeric: true, sensitivity: "base" });
  }

  function renderIndices() {
    const query = ($("#index-search").value || "").trim().toLocaleLowerCase("id");
    const visible = state.indices
      .filter((index) => [
        index.index, index.health, index.status, ...(index.active_alias_targets || [])
      ].some((value) => String(value || "").toLocaleLowerCase("id").includes(query)))
      .sort((left, right) => compareIndexRows(left, right, state.indexSort.key) * state.indexSort.direction);
    $("#kpi-indices").textContent = state.indices.length.toLocaleString("id-ID");
    $("#index-count").textContent = `${number(visible.length)} dari ${number(state.indices.length)} indeks`;
    document.querySelectorAll("[data-sort-column]").forEach((header) => {
      const active = header.dataset.sortColumn === state.indexSort.key;
      header.setAttribute("aria-sort", active ? (state.indexSort.direction > 0 ? "ascending" : "descending") : "none");
      header.querySelector("button").setAttribute("aria-pressed", String(active));
    });
    $("#indices-table").innerHTML = visible.length ? visible.map((index) => `
      <tr><td><span class="${statusClass(index.health)}">${escapeHtml(statusText(index.health))}</span></td><td class="mono">${escapeHtml(index.index)}</td><td>${escapeHtml(statusText(index.status))}</td><td>${index.docs_count == null ? "—" : number(index.docs_count)}</td><td>${index.primary_shards ?? "—"} / ${index.replica_shards ?? "—"}</td><td>${formatBytes(index.store_size_bytes)}</td><td>${index.active_alias_targets.length ? index.active_alias_targets.map(escapeHtml).join("<br>") : "—"}</td></tr>`).join("") : emptyRow(7, "Tidak ada indeks yang cocok dengan pencarian.");
  }

  function formatBytes(value) {
    if (value == null) return "—";
    if (value < 1024) return `${number(value)} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let size = value;
    let unit = -1;
    do { size /= 1024; unit += 1; } while (size >= 1024 && unit < units.length - 1);
    return `${size.toLocaleString("id-ID", { maximumFractionDigits: 1 })} ${units[unit]}`;
  }

  function healthLine(name, service) {
    const details = service.message
      ? errorLabels[service.error_code] || messageLabels[service.message] || service.message
      : service.cluster_status
        ? `Status klaster: ${statusText(service.cluster_status)}`
        : service.status === "ok" ? "Merespons normal" : "Periksa konfigurasi layanan lokal";
    return `<div class="health-row"><div><div class="health-label">${escapeHtml(name)}</div><div class="health-detail">${escapeHtml(details)}</div></div><span class="${statusClass(service.status)}">${escapeHtml(statusText(service.status))}</span></div>`;
  }

  function renderHealth() {
    if (!state.health) return;
    const health = state.health;
    $("#top-health").innerHTML = `<span class="dot ${health.status === "ok" ? "ok" : "warn"}"></span><span>${health.status === "ok" ? "Layanan normal" : "Perlu perhatian"}</span>`;
    $("#health-summary").className = statusClass(health.status);
    $("#health-summary").textContent = statusText(health.status);
    const content = healthLine("Dashboard API", health.dashboard) + healthLine("Registry SQLite", health.sqlite) + healthLine("Elasticsearch", health.elasticsearch) + healthLine(`Metadata dataset (${health.corrupt_dataset_count || 0} korup)`, health.metadata || { status: "ok" });
    $("#health-list").innerHTML = content;
    $("#system-health-list").innerHTML = content;
    $("#upload-limit").textContent = `Ukuran file maksimum: ${formatBytes(health.upload_max_bytes)}. File sementara dihapus setelah diproses.`;
  }

  function renderRuntime() {
    if (!state.runtime) return;
    $("#kpi-runtime").textContent = state.runtime.status === "active"
      ? `${state.runtime.instances.filter((item) => item.status === "active").length} aktif`
      : state.runtime.status === "not_observed" ? "Tidak teramati" : "Kedaluwarsa";
    $("#kpi-runtime-note").textContent = state.runtime.instances.length
      ? `${state.runtime.instances.length} pengamatan heartbeat`
      : "Heartbeat MCP tidak ditemukan";
    $("#runtime-list").innerHTML = state.runtime.instances.length ? state.runtime.instances.map((item) => `
      <div class="dataset-item"><div><div class="dataset-name">Proses MCP · PID ${number(item.pid)}</div><div class="dataset-meta">v${escapeHtml(item.version)} · aktif ${formatDuration(item.uptime_seconds)} · heartbeat ${number(Math.round(item.heartbeat_age_seconds))} dtk lalu</div><div class="dataset-meta mono">${escapeHtml(item.runtime_instance_id)}</div></div><div class="dataset-side"><span class="${statusClass(item.status)}">${escapeHtml(statusText(item.status))}</span></div></div>`).join("") : '<div class="empty">Belum ada heartbeat MCP yang teramati.</div>';
    $("#runtime-note").textContent = "Heartbeat hanya menunjukkan aktivitas proses, bukan status sesi MCP JSON-RPC di Claude Desktop.";
  }

  function formatDuration(seconds) {
    const total = Math.max(0, Math.floor(seconds));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    return hours ? `${hours}j ${minutes}m` : `${minutes}m`;
  }

  function renderHistory() {
    const unresolved = state.history.filter((item) => ["in_progress", "ingesting", "needs_investigation"].includes(item.status));
    for (const element of [$("#investigation-notice"), $("#history-investigation-notice")]) {
      if (unresolved.length) {
        notice(
          element,
          `${number(unresolved.length)} percobaan belum memiliki hasil akhir yang terkonfirmasi. Status ini memerlukan investigasi manual; dashboard tidak menjalankan rekonsiliasi otomatis.`,
          "info",
        );
        element.classList.add("investigation-notice");
      } else {
        clearNotice(element);
      }
    }
    const recent = state.history.slice(0, 5);
    $("#recent-history").innerHTML = recent.length ? recent.map((item) => {
      const dataset = state.datasets.find((entry) => entry.dataset_id === item.dataset_id);
      return `<tr><td>${escapeHtml(dataset?.dataset_name || shortId(item.dataset_id))}</td><td>${escapeHtml(item.source_filename)}</td><td><span class="${statusClass(item.status)}">${escapeHtml(statusText(item.status))}</span></td><td>${number(item.document_count)}</td><td>${date(item.created_at)}</td></tr>`;
    }).join("") : emptyRow(5, "Belum ada percobaan ingestion yang tercatat.");
    $("#history-table").innerHTML = state.history.length ? state.history.map((item) => {
      const dataset = state.datasets.find((entry) => entry.dataset_id === item.dataset_id);
      const failure = item.error_code ? `<div class="health-detail">${escapeHtml(item.status === "in_progress" ? "Perlu pemeriksaan registry dan Elasticsearch." : item.error_code)}</div>` : "";
      const capability = statusText(item.capability_status);
      return `<tr><td>${date(item.created_at)}</td><td>${escapeHtml(dataset?.dataset_name || shortId(item.dataset_id))}</td><td>${escapeHtml(item.source_filename)}</td><td><span class="${statusClass(item.status)}">${escapeHtml(statusText(item.status))}</span>${failure}</td><td>${number(item.document_count)}</td><td><span class="${statusClass(item.capability_status)}">${escapeHtml(capability)}</span></td><td class="mono">${escapeHtml(item.staging_index || "—")}</td></tr>`;
    }).join("") : emptyRow(7, "Belum ada percobaan ingestion yang tercatat.");
  }

  async function loadHistory(datasetId = "") {
    const selected = datasetId ? state.datasets.filter((item) => item.dataset_id === datasetId) : state.datasets;
    const responses = await Promise.all(selected.map((dataset) => api(`/api/datasets/${encodeURIComponent(dataset.dataset_id)}/ingestions`)));
    state.history = responses.flatMap((response) => response.records)
      .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
    renderHistory();
  }

  async function refreshAll() {
    $("#refresh-button").disabled = true;
    try {
      const [datasetsResult, healthResult, indicesResult, runtimeResult] = await Promise.allSettled([
        api("/api/datasets"), api("/api/health"), api("/api/elasticsearch/indices"), api("/api/mcp/runtime")
      ]);
      if (datasetsResult.status === "rejected") throw datasetsResult.reason;
      const datasetsResponse = datasetsResult.value;
      state.datasets = datasetsResponse.datasets;
      state.health = healthResult.status === "fulfilled" ? healthResult.value : {
        status: "degraded",
        dashboard: { status: "ok" },
        sqlite: { status: "unavailable", message: "Pemeriksaan kesehatan tidak dapat diselesaikan." },
        elasticsearch: { status: "unavailable", message: "Pemeriksaan kesehatan tidak dapat diselesaikan." },
        upload_max_bytes: 0
      };
      state.indices = indicesResult.status === "fulfilled" ? indicesResult.value.indices : [];
      state.runtime = runtimeResult.status === "fulfilled" ? runtimeResult.value : {
        status: "not_observed", instances: [], note: "Data heartbeat runtime tidak tersedia."
      };
      $("#kpi-datasets").textContent = number(datasetsResponse.count);
      $("#kpi-active").textContent = `${number(datasetsResponse.active_count)} aktif`;
      $("#kpi-documents").textContent = number(datasetsResponse.active_document_count);
      renderDatasets();
      renderHealth();
      renderIndices();
      if (indicesResult.status === "rejected") {
        $("#index-count").textContent = "Metadata indeks tidak tersedia";
        $("#indices-table").innerHTML = emptyRow(7, "Metadata indeks Elasticsearch tidak tersedia.");
      }
      renderRuntime();
      await loadHistory($("#history-dataset").value).catch((error) => {
        $("#recent-history").innerHTML = emptyRow(5, error.message);
        $("#history-table").innerHTML = emptyRow(7, error.message);
      });
    } catch (error) {
      $("#top-health").innerHTML = `<span class="dot bad"></span><span>Dashboard tidak tersedia</span>`;
      $("#health-list").innerHTML = `<div class="notice show error">${escapeHtml(error.message)}</div>`;
    } finally {
      $("#refresh-button").disabled = false;
    }
  }

  function showCreateForm() {
    $("#create-panel").classList.remove("hidden");
    $("#create-panel").scrollIntoView({ behavior: "smooth", block: "center" });
    $("#dataset-name").focus();
  }
  function closeCreateForm() {
    $("#create-panel").classList.add("hidden");
    clearNotice($("#create-notice"));
  }

  function renderMapping(operation) {
    const panel = $("#mapping-panel");
    const resolution = operation.mapping_resolution;
    if (!resolution) {
      panel.classList.remove("show");
      panel.innerHTML = "";
      return;
    }
    const rows = resolution.source_columns.map((source) => {
      const suggested = resolution.automatic_mapping[source] || "";
      const options = ['<option value="">Jangan petakan</option>', ...resolution.allowed_canonical_fields.map((field) => `<option value="${escapeHtml(field)}"${suggested === field ? " selected" : ""}>${escapeHtml(field)}</option>`)].join("");
      return `<label class="mapping-row"><span class="mapping-source" title="${escapeHtml(source)}">${escapeHtml(source)}</span><select data-source="${escapeHtml(source)}">${options}</select></label>`;
    }).join("");
    const issues = resolution.issues.map((issue) => `${issue.canonical}: ${issue.detail}`).join(" · ");
    panel.innerHTML = `<h3 class="card-title">Petakan kolom CSV</h3><p class="mapping-issue">${escapeHtml(issues || "Pilih kolom sumber untuk field transaksi wajib.")}</p><div>${rows}</div><div class="form-actions"><button class="button primary" id="mapping-submit" type="button">Lanjutkan ingestion</button><span class="hint">Periksa saran pemetaan dan pastikan semua field wajib sesuai.</span></div>`;
    panel.classList.add("show");
    $("#mapping-submit").addEventListener("click", submitResolvedMapping);
  }

  function selectCsv(file) {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".csv")) {
      state.selectedFile = null;
      $("#selected-file").textContent = "Format tidak sesuai. Pilih file .csv.";
      notice($("#ingest-notice"), "Pilih file dengan ekstensi .csv.", "error");
      return;
    }
    const maximum = state.health?.upload_max_bytes || 25 * 1024 * 1024;
    if (file.size > maximum) {
      state.selectedFile = null;
      $("#selected-file").textContent = "Ukuran file melampaui batas.";
      notice($("#ingest-notice"), `Ukuran maksimum file adalah ${formatBytes(maximum)}.`, "error");
      return;
    }
    state.selectedFile = file;
    $("#selected-file").textContent = `${file.name} · ${formatBytes(file.size)}`;
    clearNotice($("#ingest-notice"));
  }

  async function submitFile(mappingChoices = null) {
    const datasetId = $("#dataset-select").value;
    const file = state.selectedFile || $("#csv-file").files[0];
    if (!datasetId) {
      notice($("#ingest-notice"), "Pilih atau buat dataset sebelum mengunggah.", "error");
      return;
    }
    if (!file || !file.name.toLowerCase().endsWith(".csv")) {
      notice($("#ingest-notice"), "Pilih file CSV untuk melanjutkan.", "error");
      return;
    }
    const maximum = state.health?.upload_max_bytes || 25 * 1024 * 1024;
    if (file.size > maximum) {
      notice($("#ingest-notice"), `Ukuran maksimum file adalah ${formatBytes(maximum)}.`, "error");
      return;
    }
    const form = new FormData();
    form.append("file", file, file.name);
    if (mappingChoices) form.append("mapping_choices", JSON.stringify(mappingChoices));
    $("#ingest-button").disabled = true;
    const mappingButton = $("#mapping-submit");
    if (mappingButton) mappingButton.disabled = true;
    clearNotice($("#ingest-notice"));
    $("#mapping-panel").classList.remove("show");
    try {
      const operation = await api(`/api/datasets/${encodeURIComponent(datasetId)}/ingestions`, { method: "POST", body: form });
      state.operationId = operation.operation_id;
      state.selectedFile = file;
      notice($("#ingest-notice"), `Job ingestion ${statusText(operation.status)}. ID sementara ${operation.operation_id}.`, "info");
      pollOperation(operation.operation_id);
    } catch (error) {
      $("#ingest-button").disabled = false;
      if (mappingButton) mappingButton.disabled = false;
      notice($("#ingest-notice"), `${error.message} (${error.code})`, "error");
    }
  }

  async function submitResolvedMapping() {
    const choices = {};
    document.querySelectorAll("#mapping-panel select[data-source]").forEach((select) => {
      choices[select.dataset.source] = select.value;
    });
    await submitFile(choices);
  }

  function pollOperation(operationId) {
    if (state.pollTimer) window.clearInterval(state.pollTimer);
    const poll = async () => {
      try {
        const operation = await api(`/api/jobs/${encodeURIComponent(operationId)}`);
        if (operation.status === "queued" || operation.status === "running") {
          notice($("#ingest-notice"), `Ingestion ${statusText(operation.status).toLowerCase()}. Worker lokal sedang memproses CSV.`, "info");
          return;
        }
        window.clearInterval(state.pollTimer);
        state.pollTimer = null;
        $("#ingest-button").disabled = false;
        if (operation.status === "mapping_required") {
          notice($("#ingest-notice"), "Kolom CSV perlu dipetakan sebelum ingestion. Tinjau saran di bawah.", "info");
          renderMapping(operation);
          return;
        }
        state.selectedFile = null;
        $("#csv-file").value = "";
        $("#selected-file").textContent = "Belum ada file dipilih.";
        if (operation.status === "completed") {
          notice($("#ingest-notice"), `Ingestion konsisten selesai: ${number(operation.document_count)} dokumen. ID riwayat ${operation.ingestion_id}.`, "success");
        } else if (operation.status === "needs_investigation") {
          notice($("#ingest-notice"), "Percobaan ini belum terkonfirmasi dan memerlukan investigasi manual pada riwayat durable. Jangan ulangi unggahan; tidak ada pemulihan otomatis.", "error");
        } else {
          notice($("#ingest-notice"), `Ingestion gagal. Periksa riwayat tersimpan${operation.error_code ? ` (${operation.error_code})` : ""}.`, "error");
        }
        await refreshAll();
      } catch (error) {
        window.clearInterval(state.pollTimer);
        state.pollTimer = null;
        $("#ingest-button").disabled = false;
        notice($("#ingest-notice"), error.message, "error");
        if (error.code === "operation_not_found") await refreshAll();
      }
    };
    poll();
    state.pollTimer = window.setInterval(poll, 1400);
  }

  $("#ingest-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!state.selectedFile) state.selectedFile = $("#csv-file").files[0] || null;
    submitFile();
  });

  $("#choose-file").addEventListener("click", () => $("#csv-file").click());
  $("#csv-file").addEventListener("change", () => selectCsv($("#csv-file").files[0]));
  $("#file-drop").addEventListener("dragover", (event) => {
    event.preventDefault();
    $("#file-drop").classList.add("drag-over");
  });
  $("#file-drop").addEventListener("dragleave", (event) => {
    if (!event.currentTarget.contains(event.relatedTarget)) $("#file-drop").classList.remove("drag-over");
  });
  $("#file-drop").addEventListener("drop", (event) => {
    event.preventDefault();
    $("#file-drop").classList.remove("drag-over");
    selectCsv(event.dataTransfer.files[0]);
  });

  $("#create-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    clearNotice($("#create-notice"));
    const payload = {
      name: $("#dataset-name").value.trim(),
      description: $("#dataset-description").value,
      source_filename: $("#dataset-source").value.trim(),
      currency: $("#dataset-currency").value.trim().toUpperCase(),
      allow_subunit: $("#dataset-subunit").checked
    };
    try {
      const created = await api("/api/datasets", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
      await refreshAll();
      $("#dataset-select").value = created.dataset_id;
      closeCreateForm();
      $("#dataset-name").value = "";
      $("#dataset-description").value = "";
      $("#dataset-source").value = "";
      $("#dataset-currency").value = "IDR";
      $("#dataset-subunit").checked = false;
      notice($("#ingest-notice"), `Dataset “${created.dataset_name}” berhasil dibuat. Pilih CSV untuk memulai.`, "success");
    } catch (error) {
      notice($("#create-notice"), `${error.message} (${error.code})`, "error");
    }
  });

  document.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => setView(button.dataset.view)));
  document.querySelectorAll("[data-view-link]").forEach((button) => button.addEventListener("click", () => setView(button.dataset.viewLink)));
  document.querySelectorAll("[data-action='create-dataset']").forEach((button) => button.addEventListener("click", showCreateForm));
  document.querySelectorAll("[data-index-sort]").forEach((button) => button.addEventListener("click", () => {
    const key = button.dataset.indexSort;
    state.indexSort = {
      key,
      direction: state.indexSort.key === key ? -state.indexSort.direction : 1,
    };
    renderIndices();
  }));
  $("#index-search").addEventListener("input", renderIndices);
  $("#close-create").addEventListener("click", closeCreateForm);
  $("#cancel-create").addEventListener("click", closeCreateForm);
  $("#refresh-button").addEventListener("click", refreshAll);
  $("#history-dataset").addEventListener("change", () => loadHistory($("#history-dataset").value).catch((error) => {
    $("#history-table").innerHTML = emptyRow(7, error.message);
  }));

  refreshAll();
  window.setInterval(refreshAll, 30000);
})();
