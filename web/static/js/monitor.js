// Monitor global de red y rendimiento (window.PwMonitor)
(function (global) {
    "use strict";

    const MAX_SAMPLES = 360;
    const POLL_MS = 3000;
    const PALETTE = ["#3ca374", "#f59e0b", "#6ea8d8", "#a78bfa", "#ef4444", "#22d3ee", "#e3b341", "#ec4899"];

    const state = {
        timer: null,
        bound: false,
        mode: "cpu",
        perfChart: null,
        netChart: null,
        labels: [],
        cpu: [],
        ram: [],
        servers: {}, // id -> { name, ram: [], players: [] }
        lastData: null,
        inFlight: false
    };

    function tr(key, vars, fallback) {
        if (global.PwUtils && typeof global.PwUtils.t === "function") {
            return global.PwUtils.t(key, vars, fallback);
        }
        return fallback !== undefined ? fallback : key;
    }

    function byId(id) {
        return typeof document !== "undefined" ? document.getElementById(id) : null;
    }

    function setText(id, text) {
        const el = byId(id);
        if (el) el.textContent = String(text);
    }

    function fmtRate(bps) {
        const v = Number(bps) || 0;
        if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(2) + " MB/s";
        if (v >= 1024) return (v / 1024).toFixed(1) + " KB/s";
        return v.toFixed(0) + " B/s";
    }

    function fmtBytes(b) {
        const v = Number(b) || 0;
        if (v >= 1024 ** 3) return (v / 1024 ** 3).toFixed(2) + " GB";
        if (v >= 1024 ** 2) return (v / 1024 ** 2).toFixed(1) + " MB";
        if (v >= 1024) return (v / 1024).toFixed(1) + " KB";
        return v.toFixed(0) + " B";
    }

    function describeNetSource(net) {
        const src = String((net && net.source) || "app_http");
        const ifaceRaw = String((net && net.interface) || "");
        if (src === "container_nic") {
            const iface = ifaceRaw || "bridge";
            return {
                badge: tr("monitor.net_source.container_nic", { interface: iface }, `Contenedor (${iface})`),
                short: tr("monitor.net_source.container_nic_short", { interface: iface }, `NIC contenedor (${iface})`),
                tooltip: tr("monitor.net_source.container_nic_tooltip", { interface: iface }, `Contadores de red de la interfaz aislada del contenedor Docker (${iface}, excluyendo loopback). Incluye el panel web y el servidor Palworld, sin tráfico de otras apps del host.`)
            };
        }
        if (src === "host_nic") {
            const iface = ifaceRaw || "NIC";
            return {
                badge: tr("monitor.net_source.host_nic", { interface: iface }, `Host (${iface})`),
                short: tr("monitor.net_source.host_nic_short", { interface: iface }, `NIC host (${iface})`),
                tooltip: tr("monitor.net_source.host_nic_tooltip", { interface: iface }, `Contadores de la interfaz de red del sistema anfitrión (${iface}, excluyendo loopback). Incluye tráfico del host fuera de la app.`)
            };
        }
        return {
            badge: tr("monitor.net_source.app_http", null, "Panel HTTP/WS (solo app)"),
            short: tr("monitor.net_source.app_http_short", null, "Panel HTTP/WS"),
            tooltip: tr("monitor.net_source.app_http_tooltip", null, "Tráfico exacto HTTP y WebSocket procesado por el panel web (middleware ASGI). No mezcla tráfico de otras apps del host.")
        };
    }

    function showError(message) {
        const box = byId("monitor-error-box");
        if (!box) return;
        if (!message) {
            box.style.display = "none";
            box.textContent = "";
            return;
        }
        box.textContent = String(message);
        box.style.display = "block";
    }

    function colorFor(index) {
        return PALETTE[index % PALETTE.length];
    }

    function ensureCharts() {
        if (typeof global.Chart === "undefined") return false;
        const perfCanvas = byId("mon-chart-perf");
        const netCanvas = byId("mon-chart-net");
        if (!perfCanvas || !netCanvas) return false;

        if (!state.perfChart) {
            state.perfChart = new global.Chart(perfCanvas.getContext("2d"), {
                type: "line",
                data: { labels: [], datasets: [] },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    interaction: { mode: "index", intersect: false },
                    plugins: { legend: { display: false } },
                    scales: {
                        x: { ticks: { color: "#6b7280", maxTicksLimit: 6 }, grid: { color: "rgba(255,255,255,0.04)" } },
                        y: { beginAtZero: true, ticks: { color: "#6b7280" }, grid: { color: "rgba(255,255,255,0.06)" } }
                    }
                }
            });
        }
        if (!state.netChart) {
            state.netChart = new global.Chart(netCanvas.getContext("2d"), {
                type: "line",
                data: {
                    labels: [],
                    datasets: [
                        { label: tr("monitor.chart_rx", null, "Bajada (RX)"), data: [], borderColor: "#22d3ee", backgroundColor: "rgba(34,211,238,0.12)", fill: true, tension: 0.3, pointRadius: 0, borderWidth: 2 },
                        { label: tr("monitor.chart_tx", null, "Subida (TX)"), data: [], borderColor: "#a78bfa", backgroundColor: "rgba(167,139,250,0.12)", fill: true, tension: 0.3, pointRadius: 0, borderWidth: 2 }
                    ]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    interaction: { mode: "index", intersect: false },
                    plugins: { legend: { display: false } },
                    scales: {
                        x: { ticks: { color: "#6b7280", maxTicksLimit: 6 }, grid: { color: "rgba(255,255,255,0.04)" } },
                        y: {
                            beginAtZero: true,
                            ticks: { color: "#6b7280", callback: (v) => (v / 1024).toFixed(1) + " KB/s" },
                            grid: { color: "rgba(255,255,255,0.06)" }
                        }
                    }
                }
            });
        }
        return true;
    }

    function buildPerfDatasets() {
        const ids = Object.keys(state.servers);
        if (state.mode === "cpu") {
            return [{ label: tr("monitor.dataset_cpu", null, "CPU App (Panel + Palworld %)"), data: state.cpu.slice(), color: "#f59e0b" }];
        }
        if (state.mode === "ram") {
            return [{ label: tr("monitor.dataset_ram", null, "RAM App (Panel + Palworld %)"), data: state.ram.slice(), color: "#3ca374" }];
        }
        const key = state.mode === "players" ? "players" : "ram";
        return ids.map((id, idx) => ({
            label: state.servers[id].name,
            data: state.servers[id][key].slice(),
            color: colorFor(idx)
        }));
    }

    function renderPerfChart() {
        setText("mon-samples-perf", tr("monitor.samples", { count: state.labels.length }, `${state.labels.length} muestras`));
        const sets = buildPerfDatasets();
        const legend = byId("mon-perf-legend");
        if (legend) {
            legend.innerHTML = "";
            sets.forEach((s) => {
                const item = document.createElement("span");
                item.style.cssText = "display:inline-flex;align-items:center;gap:5px;color:var(--text-muted);";
                const dot = document.createElement("span");
                dot.style.cssText = `display:inline-block;width:10px;height:10px;border-radius:2px;background:${s.color};`;
                const label = document.createElement("span");
                label.textContent = s.label;
                item.appendChild(dot);
                item.appendChild(label);
                legend.appendChild(item);
            });
        }
        if (!ensureCharts()) return;
        state.perfChart.data.labels = state.labels.slice();
        state.perfChart.data.datasets = sets.map((s) => ({
            label: s.label,
            data: s.data,
            borderColor: s.color,
            backgroundColor: s.color + "22",
            fill: false,
            tension: 0.3,
            pointRadius: 0,
            borderWidth: 2
        }));
        const suggestedMax = (state.mode === "cpu" || state.mode === "ram") ? 100 : undefined;
        state.perfChart.options.scales.y.suggestedMax = suggestedMax;
        state.perfChart.update("none");
    }

    function renderNetChart(history, net) {
        let list = Array.isArray(history) ? history.slice() : [];
        if (list.length === 0 && net) {
            const label = (state.lastData && state.lastData.metrics && state.lastData.metrics.label) ||
                new Date().toLocaleTimeString([], { hour12: false });
            list = [{
                timestamp: label,
                rx_bps: Number(net.rx_bps) || 0,
                tx_bps: Number(net.tx_bps) || 0
            }];
        }
        setText("mon-samples-net", tr("monitor.samples", { count: list.length }, `${list.length} muestras`));
        if (!ensureCharts()) return;
        if (state.netChart.data.datasets[0]) {
            state.netChart.data.datasets[0].label = tr("monitor.chart_rx", null, "Bajada (RX)");
        }
        if (state.netChart.data.datasets[1]) {
            state.netChart.data.datasets[1].label = tr("monitor.chart_tx", null, "Subida (TX)");
        }
        state.netChart.data.labels = list.map((s) => s.timestamp);
        state.netChart.data.datasets[0].data = list.map((s) => s.rx_bps);
        state.netChart.data.datasets[1].data = list.map((s) => s.tx_bps);
        state.netChart.update("none");
    }

    function pushSample(data) {
        const cur = data.metrics || data.current || {};
        const hist = data.history || {};
        if (state.labels.length === 0 && Array.isArray(hist.labels) && hist.labels.length > 0) {
            const len = hist.labels.length;
            state.labels = hist.labels.slice(-MAX_SAMPLES);
            state.cpu = (Array.isArray(hist.cpu) ? hist.cpu : new Array(len).fill(0)).slice(-MAX_SAMPLES).map((v) => Number(v) || 0);
            state.ram = (Array.isArray(hist.ram) ? hist.ram : new Array(len).fill(0)).slice(-MAX_SAMPLES).map((v) => Number(v) || 0);
        }

        const label = cur.label || (typeof data.timestamp === "string" && data.timestamp.includes("T")
            ? data.timestamp.slice(11, 19)
            : (data.timestamp || new Date().toLocaleTimeString([], { hour12: false })));
        const cpuVal = Number(cur.app_cpu_percent !== undefined ? cur.app_cpu_percent : cur.cpu_percent) || 0;
        const ramVal = Number(cur.app_ram_percent !== undefined ? cur.app_ram_percent : cur.ram_percent) || 0;

        if (state.labels.length === 0 || state.labels[state.labels.length - 1] !== label) {
            state.labels.push(label);
            state.cpu.push(cpuVal);
            state.ram.push(ramVal);
        }

        const seen = new Set();
        (data.instances || []).forEach((inst) => {
            const id = String(inst.id);
            seen.add(id);
            if (!state.servers[id]) {
                state.servers[id] = { name: inst.name || id, ram: [], players: [] };
                const pad = Math.max(0, state.labels.length - 1);
                state.servers[id].ram = new Array(pad).fill(0);
                state.servers[id].players = new Array(pad).fill(0);
            }
            state.servers[id].name = inst.name || id;
            while (state.servers[id].ram.length < state.labels.length - 1) {
                state.servers[id].ram.push(0);
                state.servers[id].players.push(0);
            }
            if (state.servers[id].ram.length < state.labels.length) {
                state.servers[id].ram.push(Number(inst.ram_gb) || 0);
                state.servers[id].players.push(Number(inst.players_online) || 0);
            } else {
                state.servers[id].ram[state.servers[id].ram.length - 1] = Number(inst.ram_gb) || 0;
                state.servers[id].players[state.servers[id].players.length - 1] = Number(inst.players_online) || 0;
            }
        });
        Object.keys(state.servers).forEach((id) => {
            if (!seen.has(id)) {
                delete state.servers[id];
            }
        });

        while (state.labels.length > MAX_SAMPLES) {
            state.labels.shift();
            state.cpu.shift();
            state.ram.shift();
            Object.keys(state.servers).forEach((id) => {
                state.servers[id].ram.shift();
                state.servers[id].players.shift();
            });
        }
    }

    function renderKpis(data) {
        const cur = data.metrics || data.current || {};
        const limits = cur.limits || {};
        const net = data.network || {};
        const appCpu = Number(cur.app_cpu_percent !== undefined ? cur.app_cpu_percent : cur.cpu_percent) || 0;
        const appRamPct = Number(cur.app_ram_percent !== undefined ? cur.app_ram_percent : cur.ram_percent) || 0;
        const appRamGb = Number(
            cur.app_ram_gb !== undefined ? cur.app_ram_gb
                : (cur.ram_used_gb !== undefined ? cur.ram_used_gb : ((Number(cur.memory_mb) || 0) / 1024))
        ) || 0;
        const ramTotalGb = Number(
            cur.ram_total_gb !== undefined ? cur.ram_total_gb
                : (limits.mem_limit_gb !== undefined && limits.mem_limit_gb !== null ? limits.mem_limit_gb : ((Number(cur.assigned_memory_mb) || 0) / 1024))
        ) || 0;
        const cpuLimit = cur.cpu_limit_cores || limits.cpu_limit || null;
        const numCores = cur.num_cores || cpuLimit || "-";
        const cpuLimitLabel = cpuLimit
            ? tr("monitor.kpi_cpu_limit", { cores: cpuLimit }, `Límite ${cpuLimit} vCPU`)
            : `${numCores} vCPU`;
        const palCpu = Number(cur.pal_cpu_percent !== undefined ? cur.pal_cpu_percent : cur.ark_cpu_percent) || 0;
        const panelCpu = Number(cur.panel_cpu_percent !== undefined ? cur.panel_cpu_percent : Math.max(0, appCpu - palCpu)) || 0;
        const panelRamGb = Number(cur.panel_ram_gb !== undefined ? cur.panel_ram_gb : Math.max(0, appRamGb - (Number(cur.pal_ram_gb) || 0))) || 0;

        setText("mon-kpi-cpu", `${appCpu.toFixed(1)}%`);
        setText("mon-kpi-cpu-sub", tr("monitor.kpi_cpu_sub", {
            panel: panelCpu.toFixed(1),
            ark: palCpu.toFixed(1),
            limit: cpuLimitLabel
        }, `Panel ${panelCpu.toFixed(1)}% · Palworld ${palCpu.toFixed(1)}% (${cpuLimitLabel})`));
        setText("mon-kpi-ram", `${appRamPct.toFixed(1)}%`);
        setText("mon-kpi-ram-sub", tr("monitor.kpi_ram_sub", {
            used: appRamGb.toFixed(2),
            total: ramTotalGb,
            panel: panelRamGb.toFixed(2)
        }, `${appRamGb.toFixed(2)} / ${ramTotalGb} GB (Panel ${panelRamGb.toFixed(2)} GB)`));

        const appDiskGb = Number(cur.app_disk_used_gb !== undefined ? cur.app_disk_used_gb : cur.disk_used_gb) || 0;
        const diskQuotaGb = Number(cur.disk_quota_gb !== undefined ? cur.disk_quota_gb : limits.disk_quota_gb) || 0;
        const diskPct = Number(cur.app_disk_percent !== undefined ? cur.app_disk_percent : cur.disk_percent) || 0;
        if (diskQuotaGb > 0) {
            setText("mon-kpi-disk", `${appDiskGb.toFixed(2)} / ${diskQuotaGb} GB`);
            setText("mon-kpi-disk-sub", tr("monitor.kpi_disk_quota_sub", {
                pct: diskPct.toFixed(1)
            }, `${diskPct.toFixed(1)}% de la cuota DISK_QUOTA_GB`));
        } else {
            setText("mon-kpi-disk", `${appDiskGb.toFixed(2)} GB`);
            setText("mon-kpi-disk-sub", tr("monitor.kpi_disk_no_quota_vol", {
                total: cur.disk_total_gb || 0
            }, `Sin cuota fija (Volumen: ${cur.disk_total_gb || 0} GB)`));
        }

        const netInfo = describeNetSource(net);
        setText("mon-kpi-net", `↓ ${fmtRate(net.rx_bps)} · ↑ ${fmtRate(net.tx_bps)}`);
        setText("mon-kpi-net-sub", tr("monitor.kpi_net_avg_src", {
            rx: fmtRate(net.avg_rx_bps),
            tx: fmtRate(net.avg_tx_bps),
            source: netInfo.short
        }, `Media: ↓ ${fmtRate(net.avg_rx_bps)} · ↑ ${fmtRate(net.avg_tx_bps)} · ${netInfo.short}`));
        setText("mon-kpi-peaks", `↓ ${fmtRate(net.peak_rx_bps)} · ↑ ${fmtRate(net.peak_tx_bps)}`);
        setText("mon-kpi-peaks-sub", tr("monitor.kpi_peaks_sub", {
            rx: fmtBytes(net.total_rx_bytes),
            tx: fmtBytes(net.total_tx_bytes)
        }, `Transferido: ↓ ${fmtBytes(net.total_rx_bytes)} · ↑ ${fmtBytes(net.total_tx_bytes)}`));

        const list = Array.isArray(data.instances) ? data.instances : [];
        const totalInstances = data.total_instances !== undefined ? data.total_instances : list.length;
        const onlineInstances = data.online_instances !== undefined
            ? data.online_instances
            : list.filter((i) => i && i.status === "RUNNING").length;
        const playersTotal = data.players_online_total !== undefined
            ? data.players_online_total
            : (data.players_online || 0);

        setText("mon-kpi-players", tr("monitor.kpi_players_val", {
            players: playersTotal,
            online: onlineInstances,
            total: totalInstances
        }, `${playersTotal} jug · ${onlineInstances} / ${totalInstances} online`));
        setText("mon-kpi-net-err", tr("monitor.kpi_net_err", {
            drops: net.drops || 0,
            errors: net.errors || 0
        }, `${net.drops || 0} drop · ${net.errors || 0} err`));

        const srcBadge = byId("mon-net-source");
        if (srcBadge) {
            srcBadge.textContent = net.source_label || netInfo.badge;
            srcBadge.title = netInfo.tooltip;
        }
        const netCard = byId("mon-kpi-net-card");
        if (netCard) netCard.title = netInfo.tooltip;
        const peaksCard = byId("mon-kpi-peaks-card");
        if (peaksCard) peaksCard.title = netInfo.tooltip;
    }

    function renderServersTable(data) {
        const tbody = byId("mon-servers-tbody");
        if (!tbody) return;
        tbody.innerHTML = "";
        const list = data.instances || [];
        if (list.length === 0) {
            const trEl = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 4;
            td.style.cssText = "padding: 20px; text-align: center; color: var(--text-dim);";
            td.textContent = tr("monitor.servers_empty", null, "Sin servidores creados.");
            trEl.appendChild(td);
            tbody.appendChild(trEl);
            return;
        }
        list.forEach((inst) => {
            const trEl = document.createElement("tr");
            trEl.style.borderBottom = "1px solid var(--border-color)";
            const statusLabel = inst.status === "RUNNING"
                ? tr("monitor.status_online", null, "En línea")
                : (inst.status === "STARTING"
                    ? tr("monitor.status_starting", null, "Iniciando")
                    : tr("monitor.status_stopped", null, "Detenido"));
            const cells = [
                inst.name || inst.id,
                statusLabel,
                `${inst.players_online || 0} / ${inst.max_players || 0}`,
                `${(Number(inst.ram_gb) || 0).toFixed(2)} GB`
            ];
            cells.forEach((text, idx) => {
                const td = document.createElement("td");
                td.style.cssText = "padding: 9px 14px; color: var(--text-main);";
                if (idx === 1) {
                    td.style.color = inst.status === "RUNNING" ? "#4ab885" : "var(--text-dim)";
                }
                td.textContent = text;
                trEl.appendChild(td);
            });
            tbody.appendChild(trEl);
        });
    }

    function updateModeButtons() {
        const btns = document.querySelectorAll(".mon-mode-btn");
        for (let i = 0; i < btns.length; i++) {
            const active = btns[i].getAttribute("data-mon-mode") === state.mode;
            btns[i].className = active ? "btn btn-secondary mon-mode-btn" : "btn btn-outline mon-mode-btn";
        }
    }

    async function fetchOnce() {
        if (state.inFlight) return;
        state.inFlight = true;
        let res;
        try {
            res = await global.fetch("/api/system/monitor", {
                cache: "no-store",
                credentials: "same-origin"
            });
        } catch (err) {
            if (typeof console !== "undefined" && typeof console.error === "function") {
                console.error("[PwMonitor] Network error fetching /api/system/monitor:", err);
            }
            showError(tr("monitor.error_network", null, "No se pudo cargar el monitor global (error de red)."));
            state.inFlight = false;
            return;
        }

        try {
            if (!res.ok) {
                let detail = tr("common.http_error", { status: res.status }, `Error HTTP ${res.status}`);
                try {
                    const body = await res.json();
                    if (body && typeof body.detail === "string") detail = body.detail;
                } catch (_) {}
                showError(detail);
                return;
            }
            showError("");
            const data = await res.json();
            state.lastData = data;
            pushSample(data);
            renderKpis(data);
            renderServersTable(data);
            renderPerfChart();
            renderNetChart((data.network && data.network.history) || [], data.network || null);
        } catch (err) {
            if (typeof console !== "undefined" && typeof console.error === "function") {
                console.error("[PwMonitor] Error processing monitor data:", err);
            }
            const msg = (err && err.message) ? String(err.message) : "error desconocido";
            showError(tr("monitor.error_render", { detail: msg }, `Error al procesar datos del monitor global: ${msg}`));
        } finally {
            state.inFlight = false;
        }
    }

    function rerenderFromState() {
        if (state.lastData) {
            renderKpis(state.lastData);
            renderServersTable(state.lastData);
            renderPerfChart();
            renderNetChart((state.lastData.network && state.lastData.network.history) || [], state.lastData.network || null);
        } else {
            renderPerfChart();
            setText("mon-samples-perf", tr("monitor.samples", { count: state.labels.length }, `${state.labels.length} muestras`));
            setText("mon-samples-net", tr("monitor.samples", { count: 0 }, "0 muestras"));
            const srcBadge = byId("mon-net-source");
            if (srcBadge) {
                srcBadge.textContent = tr("monitor.net_source_detecting", null, "Detectando origen...");
                srcBadge.title = tr("monitor.net_source_title", null, "Origen de los contadores de red");
            }
        }
    }

    function clearHistory() {
        state.labels = [];
        state.cpu = [];
        state.ram = [];
        state.servers = {};
        renderPerfChart();
        if (state.netChart) {
            state.netChart.data.labels = [];
            state.netChart.data.datasets.forEach((d) => { d.data = []; });
            state.netChart.update("none");
        }
        setText("mon-samples-net", tr("monitor.samples", { count: 0 }, "0 muestras"));
    }

    function bindOnce() {
        if (state.bound || typeof document === "undefined") return;
        state.bound = true;
        const clearBtn = byId("btn-monitor-clear");
        if (clearBtn) clearBtn.addEventListener("click", clearHistory);
        const btns = document.querySelectorAll(".mon-mode-btn");
        for (let i = 0; i < btns.length; i++) {
            btns[i].addEventListener("click", function () {
                state.mode = this.getAttribute("data-mon-mode") || "cpu";
                updateModeButtons();
                renderPerfChart();
            });
        }
    }

    if (typeof global.addEventListener === "function") {
        global.addEventListener("pw:language_changed", rerenderFromState);
    }

    function start() {
        bindOnce();
        updateModeButtons();
        fetchOnce();
        if (!state.timer) {
            state.timer = global.setInterval(fetchOnce, POLL_MS);
        }
    }

    function stop() {
        if (state.timer) {
            global.clearInterval(state.timer);
            state.timer = null;
        }
    }

    global.PwMonitor = {
        load: start,
        start,
        stop,
        fetchOnce,
        clearHistory,
        rerenderFromState,
        formatRate: fmtRate,
        formatBytes: fmtBytes,
        getState() { return state; }
    };
})(typeof window !== "undefined" ? window : globalThis);
