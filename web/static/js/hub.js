// Hub de servidores Palworld y navegación dual (hub | server)
(function (window, document) {
  "use strict";

  const STORAGE_KEY_INSTANCE = "pw_active_instance";
  const STORAGE_KEY_VIEW = "pw_view_mode";

  const state = {
    instances: [],
    suggestedPorts: null,
    activeInstanceId: "",
    viewMode: "hub",
    isSyncingMode: false,
    searchQuery: "",
    pollTimer: null
  };

  function hasPermission(perm) {
    const ctx = window.__PW_CTX__;
    if (!ctx || !Array.isArray(ctx.permissions)) return true;
    if (ctx.permissions.indexOf("*") !== -1) return true;
    return ctx.permissions.indexOf(perm) !== -1;
  }

  function esc(v) {
    if (window.PwUtils && typeof window.PwUtils.escapeHtml === "function") {
      return window.PwUtils.escapeHtml(v);
    }
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function tr(key, vars, fallback) {
    let text = fallback || key;
    if (window.I18n && typeof window.I18n.t === "function") {
      const val = window.I18n.t(key, fallback);
      if (val && val !== key) text = val;
    }
    if (vars && typeof vars === "object") {
      Object.keys(vars).forEach(function (k) {
        text = text.replace(new RegExp("\\{" + k + "\\}", "g"), String(vars[k]));
      });
    }
    return text;
  }

  function notify(msg, type) {
    const mapped = type === "error" ? "danger" : (type || "info");
    if (window.App && typeof window.App.showToast === "function") {
      window.App.showToast(msg, mapped);
    }
  }

  async function askConfirm(opts) {
    if (window.App && typeof window.App.confirm === "function") {
      return window.App.confirm(opts);
    }
    return window.confirm((opts && opts.message) || "¿Confirmar acción?");
  }

  function getShell() {
    return document.getElementById("app-shell");
  }

  function getHost() {
    return window.location.hostname || "127.0.0.1";
  }

  function findInstance(instanceId) {
    return state.instances.find(function (inst) {
      return inst.id === instanceId;
    }) || null;
  }

  function normalizeStatus(rawStatus) {
    const upper = String(rawStatus || "OFFLINE").toUpperCase();
    if (upper === "RUNNING" || upper === "ONLINE") return "RUNNING";
    if (upper === "INSTALLING") return "INSTALLING";
    if (upper === "STARTING") return "STARTING";
    if (upper === "STOPPING") return "STOPPING";
    if (upper === "ERROR") return "ERROR";
    return "OFFLINE";
  }

  function statusLabel(status, isInstalled) {
    if (status === "RUNNING") return tr("hub.status_running", null, "En línea");
    if (status === "INSTALLING") return tr("hub.status_installing", null, "Instalando...");
    if (status === "STARTING") return tr("hub.status_starting", null, "Iniciando");
    if (status === "STOPPING") return tr("hub.status_stopping", null, "Deteniendo");
    if (status === "ERROR") return tr("hub.status_error", null, "Error");
    if (isInstalled === false) return tr("hub.status_pending_install", null, "Pendiente de instalación");
    return tr("hub.status_offline", null, "Apagado");
  }

  function statusDotClass(status) {
    if (status === "RUNNING") return "running";
    if (status === "INSTALLING") return "installing";
    if (status === "STARTING" || status === "STOPPING") return "starting";
    return "offline";
  }

  function setActiveInstanceCookie(instanceId) {
    if (!instanceId) return;
    try {
      document.cookie = "pw_instance=" + encodeURIComponent(instanceId) + "; path=/; max-age=31536000; SameSite=Lax";
    } catch (_) {}
  }

  function updateNavGroupsVisibility(mode) {
    const hubGroup = document.getElementById("nav-hub-group");
    const serverGroup = document.getElementById("nav-server-group");
    const backBtn = document.getElementById("btn-back-to-hub");

    if (hubGroup) {
      hubGroup.setAttribute("aria-hidden", mode === "hub" ? "false" : "true");
    }
    if (serverGroup) {
      serverGroup.setAttribute("aria-hidden", mode === "server" ? "false" : "true");
    }
    if (backBtn) {
      backBtn.style.display = mode === "server" ? "" : "none";
    }
  }

  function updateHeaderAndBannerForInstance(inst) {
    const singleName = document.getElementById("pw-single-server-name");
    const singleDot = document.getElementById("pw-single-status-dot");
    const connectBox = document.getElementById("header-connect-box");
    const connectAddr = document.getElementById("header-connect-addr");

    if (!inst) {
      if (singleName) singleName.textContent = tr("header.no_servers", null, "Sin servidores");
      if (singleDot) singleDot.style.background = "var(--status-offline)";
      if (connectBox) {
        connectBox.setAttribute("data-query-port", "27015");
        connectBox.setAttribute("data-server-port", "8211");
        connectBox.setAttribute("data-public-address", "");
      }
      if (connectAddr) {
        connectAddr.textContent = "-";
        connectAddr.setAttribute("title", "");
      }
      return;
    }

    const displayName = inst.name || inst.id;
    const serverPort = inst.server_port || 8211;
    const queryPort = inst.query_port || 27015;
    const status = normalizeStatus(inst.status);

    if (singleName) singleName.textContent = displayName;
    if (singleDot) {
      singleDot.style.background = status === "RUNNING"
        ? "var(--status-online)"
        : (status === "STARTING" || status === "STOPPING" ? "var(--status-starting, #d29922)" : "var(--status-offline)");
    }

    const select = document.getElementById("pw-server-select");
    if (select && select.value !== inst.id) {
      select.value = inst.id;
    }

    const publicAddr = (inst.public_address || "").trim();
    const displayAddr = publicAddr || (getHost() + ":" + serverPort);
    if (connectBox) {
      connectBox.setAttribute("data-query-port", String(queryPort));
      connectBox.setAttribute("data-server-port", String(serverPort));
      connectBox.setAttribute("data-public-address", publicAddr);
    }

    if (connectAddr) {
      connectAddr.textContent = displayAddr;
      connectAddr.setAttribute("title", displayAddr);
    }

    const topName = document.getElementById("top-server-name");
    if (topName) topName.textContent = displayName;

    if (window.Settings && typeof window.Settings.syncPlayitInfo === "function") {
      window.Settings.syncPlayitInfo(inst);
    }
    if (window.Webhooks && typeof window.Webhooks.syncInstanceConnectionPreview === "function") {
      window.Webhooks.syncInstanceConnectionPreview(inst);
    }
  }

  function syncInstanceSelectOptions() {
    const select = document.getElementById("pw-server-select");
    const singleBadge = document.getElementById("pw-single-badge");
    if (!select) return;

    if (state.instances.length > 1) {
      if (singleBadge) singleBadge.style.display = "none";
      select.style.display = "";
      select.innerHTML = state.instances.map(function (inst) {
        const selected = inst.id === state.activeInstanceId ? " selected" : "";
        const label = inst.name || inst.id;
        return '<option value="' + esc(inst.id) + '"' + selected + ">" + esc(label) + "</option>";
      }).join("");
    } else {
      select.style.display = "none";
      if (singleBadge) singleBadge.style.display = "inline-flex";
    }
  }

  function fmtNetRate(bps) {
    const v = Number(bps) || 0;
    if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + " MB/s";
    if (v >= 1024) return (v / 1024).toFixed(1) + " KB/s";
    return v.toFixed(0) + " B/s";
  }

  async function refreshHubGlobalMetrics() {
    if (typeof window.fetch !== "function") return;
    try {
      const res = await window.fetch("/api/system/monitor", { cache: "no-store", credentials: "same-origin" });
      if (!res.ok) return;
      const data = await res.json();
      const cur = data.metrics || {};
      const net = data.network || {};

      const ramEl = document.getElementById("hub-kpi-ram");
      if (ramEl) {
        const ramUsedGb = cur.app_ram_gb !== undefined
          ? Number(cur.app_ram_gb)
          : ((Number(cur.memory_mb) || 0) / 1024);
        const ramTotalGb = cur.ram_total_gb !== undefined
          ? Number(cur.ram_total_gb)
          : ((Number(cur.assigned_memory_mb) || 8192) / 1024);
        ramEl.textContent = ramUsedGb.toFixed(2) + " / " + ramTotalGb.toFixed(1) + " GB";
      }

      const cpuEl = document.getElementById("hub-kpi-cpu");
      if (cpuEl) {
        const cpuPct = Number(cur.app_cpu_percent !== undefined ? cur.app_cpu_percent : cur.cpu_percent) || 0;
        const cores = cur.cpu_limit_cores || cur.num_cores || "-";
        cpuEl.textContent = cores + " vCPU (" + cpuPct.toFixed(1) + "%)";
      }

      const diskEl = document.getElementById("hub-kpi-disk");
      if (diskEl) {
        const diskUsedGb = cur.app_disk_used_gb !== undefined
          ? Number(cur.app_disk_used_gb)
          : ((Number(cur.disk_used_mb) || 0) / 1024);
        const diskQuotaGb = cur.disk_quota_gb !== undefined
          ? Number(cur.disk_quota_gb)
          : ((Number(cur.disk_limit_mb) || 0) / 1024);
        diskEl.textContent = diskQuotaGb > 0
          ? diskUsedGb.toFixed(2) + " / " + diskQuotaGb.toFixed(1) + " GB"
          : diskUsedGb.toFixed(2) + " GB";
      }

      const netEl = document.getElementById("hub-kpi-net");
      if (netEl) {
        netEl.textContent = "↓ " + fmtNetRate(net.rx_bps) + " · ↑ " + fmtNetRate(net.tx_bps);
      }
    } catch (_) {}
  }

  function syncSummaryKpis(skipFetch) {
    const instances = state.instances;
    const onlineNodes = instances.filter(function (i) {
      return normalizeStatus(i.status) === "RUNNING";
    }).length;
    const totalPlayers = instances.reduce(function (acc, i) {
      return acc + (Number(i.players_online) || 0);
    }, 0);
    const totalRamGb = instances.reduce(function (acc, i) {
      return acc + (Number(i.ram_gb) || 0);
    }, 0);

    const summaryNodes = document.getElementById("hub-summary-nodes");
    if (summaryNodes) {
      summaryNodes.textContent = tr("hub.nodes_val_compact", { total: instances.length, online: onlineNodes }, instances.length + " (" + onlineNodes + " online)");
    }

    const summaryPlayers = document.getElementById("hub-summary-players");
    if (summaryPlayers) {
      summaryPlayers.textContent = tr("hub.players_val", { count: totalPlayers }, totalPlayers + " online");
    }

    const summaryRam = document.getElementById("hub-summary-ram");
    if (summaryRam) {
      summaryRam.textContent = totalRamGb.toFixed(2) + " GB";
    }

    const updatedEl = document.getElementById("hub-last-updated");
    if (updatedEl) {
      const timeStr = new Date().toLocaleTimeString();
      updatedEl.textContent = tr("hub.updated_at", { time: timeStr }, "Actualizado: " + timeStr);
    }

    if (!skipFetch) {
      refreshHubGlobalMetrics();
    }
  }

  function renderHubCards() {
    const grid = document.getElementById("pw-instances-grid");
    if (!grid) return;

    if (!state.instances.length) {
      const canCreate = hasPermission("instances");
      grid.innerHTML =
        '<div class="hub-empty-state" style="text-align: center; padding: 40px 24px; border: 1px dashed var(--border-color); border-radius: var(--radius-md); background: var(--bg-input); grid-column: 1 / -1; display: flex; flex-direction: column; align-items: center; gap: 12px;">' +
          '<div style="width: 44px; height: 44px; border-radius: 10px; background: rgba(60, 163, 116, 0.12); border: 1px solid rgba(60, 163, 116, 0.3); display: flex; align-items: center; justify-content: center; color: var(--accent-primary);">' +
            '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><line x1="6" y1="6.5" x2="6.01" y2="6.5"/><line x1="6" y1="17.5" x2="6.01" y2="17.5"/></svg>' +
          '</div>' +
          '<div style="font-size: 0.96rem; font-weight: 600; color: var(--text-main);">' +
            esc(tr("hub.empty_title", null, "Sin servidores configurados")) +
          '</div>' +
          '<div style="font-size: 0.84rem; color: var(--text-dim); max-width: 440px;">' +
            esc(tr("hub.empty_cards", null, "No hay servidores registrados. Pulsa + Nuevo Servidor para crear el primero.")) +
          '</div>' +
          (canCreate
            ? '<button type="button" class="btn btn-primary" onclick="window.PwHub && window.PwHub.openAddInstanceModal()" style="padding: 8px 18px; font-size: 0.84rem; margin-top: 4px;">' +
                '+ ' + esc(tr("hub.new_server", null, "Nuevo Servidor")) +
              '</button>'
            : '') +
        "</div>";
      return;
    }

    const q = (state.searchQuery || "").trim().toLowerCase();
    const visibleInstances = q
      ? state.instances.filter(function (inst) {
          const hay = [inst.name, inst.map, inst.id, inst.server_port, inst.rcon_port, inst.public_address].join(" ").toLowerCase();
          return hay.indexOf(q) !== -1;
        })
      : state.instances;

    if (!visibleInstances.length) {
      grid.innerHTML =
        '<div style="text-align: center; padding: 32px; color: var(--text-dim); grid-column: 1 / -1;">' +
        esc(tr("hub.empty_search", null, "No se encontraron servidores con ese filtro.")) +
        "</div>";
      return;
    }

    const host = getHost();
    const canManageInstances = hasPermission("instances");
    grid.innerHTML = visibleInstances.map(function (inst) {
      const status = normalizeStatus(inst.status);
      const isInstalled = inst.is_installed !== false;
      const isRunning = status === "RUNNING";
      const isInstalling = status === "INSTALLING";
      const isStarting = status === "STARTING";
      const isStopping = status === "STOPPING";
      const isActive = inst.id === state.activeInstanceId;
      const mapName = inst.map || "Palpagos";
      const displayName = inst.name || inst.id;
      const serverPort = inst.server_port || 8211;
      const queryPort = inst.query_port || 27015;
      const rconPort = inst.rcon_port || 25575;
      const restPort = inst.rest_api_port || 8212;
      const maxPlayers = inst.max_players || 32;
      const playersOnline = Number(inst.players_online) || 0;
      const ramGb = Number(inst.ram_gb) || 0;
      const publicAddr = (inst.public_address || "").trim();
      const connectStr = publicAddr || (host + ":" + serverPort);
      const safeId = esc(inst.id);
      const safeName = esc(displayName);
      const safeMap = esc(mapName);
      const activeBorder = isActive ? " border-color: rgba(60, 163, 116, 0.55);" : "";
      const stLabel = statusLabel(status, isInstalled);

      const powerButtons = isInstalling
        ? '<button type="button" class="btn btn-outline" disabled style="padding: 6px 10px; font-size: 0.78rem; color: #58a6ff; border-color: rgba(88, 166, 255, 0.45); opacity: 0.85; cursor: not-allowed;">' + esc(tr("hub.status_installing", null, "Instalando...")) + "</button>"
        : isStopping
        ? '<button type="button" class="btn btn-outline" disabled style="padding: 6px 10px; font-size: 0.78rem; opacity: 0.55; cursor: not-allowed;">' + esc(tr("hub.status_stopping", null, "Deteniendo...")) + "</button>"
        : (isRunning || isStarting)
        ? '<button type="button" class="btn btn-outline" data-hub-action="stop" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 10px; font-size: 0.78rem; color: var(--status-offline); border-color: rgba(248, 81, 73, 0.4);">' + esc(tr("btn.stop", null, "Detener")) + "</button>" +
          (isRunning ? '<button type="button" class="btn btn-secondary" data-hub-action="restart" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 10px; font-size: 0.78rem;">' + esc(tr("btn.restart", null, "Reiniciar")) + "</button>" : "")
        : '<button type="button" class="btn btn-secondary" data-hub-action="start" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("btn.start", null, "Iniciar")) + "</button>";

      const editButton = canManageInstances
        ? '<button type="button" class="btn btn-secondary" data-hub-action="edit" data-instance-id="' + safeId + '" style="padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("btn.edit", null, "Editar")) + "</button>"
        : "";

      const deleteButton = canManageInstances
        ? '<button type="button" class="btn btn-danger" data-hub-action="delete" data-instance-id="' + safeId + '" data-instance-name="' + safeName + '" style="padding: 6px 12px; font-size: 0.78rem;" title="' + esc(tr("hub.delete_node_title", null, "Eliminar servidor")) + '">' + esc(tr("btn.delete", null, "Eliminar")) + "</button>"
        : "";

      return (
        '<article class="hub-server-card" data-instance-card="' + safeId + '" style="' + activeBorder + '">' +
          '<div class="hub-card-top">' +
            '<div style="display: flex; align-items: center; gap: 9px; min-width: 0;">' +
              '<span class="hub-status-dot ' + statusDotClass(status) + '" title="' + esc(stLabel) + '"></span>' +
              '<div style="min-width: 0;">' +
                '<h4 class="hub-card-title" style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">' + safeName + "</h4>" +
                '<div class="hub-card-sub">' + safeMap + " · " + esc(stLabel) + "</div>" +
              "</div>" +
            "</div>" +
            '<div style="display: flex; align-items: center; gap: 6px; flex-shrink: 0;">' +
              '<span class="badge" style="font-size: 0.68rem; text-transform: uppercase;">' + esc(stLabel) + "</span>" +
            "</div>" +
          "</div>" +

          '<div class="hub-card-addr" style="display: flex; flex-direction: column; gap: 4px;">' +
            '<div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; width: 100%;">' +
              '<span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="' + esc(publicAddr ? "Playit.gg / Público" : "Palworld UDP") + '">' + esc(connectStr) + "</span>" +
              '<button type="button" class="btn btn-outline" data-hub-action="copy" data-server-port="' + esc(serverPort) + '" data-public-address="' + esc(publicAddr) + '" style="padding: 2px 7px; font-size: 0.68rem;">' + esc(tr("btn.copy", null, "Copiar")) + "</button>" +
            "</div>" +
            '<div style="font-size: 0.69rem; color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">Juego: ' + esc(serverPort) + " · RCON: " + esc(rconPort) + " · REST: " + esc(restPort) + "</div>" +
          "</div>" +

          '<div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; font-size: 0.76rem; color: var(--text-muted);">' +
            '<div style="background: var(--bg-input); border: 1px solid var(--border-color); border-radius: 6px; padding: 6px 8px;">' +
              '<div style="font-size: 0.66rem; color: var(--text-dim); text-transform: uppercase;">' + esc(tr("hub.card_players", null, "Jugadores")) + "</div>" +
              '<div style="font-weight: 700; color: var(--text-main); margin-top: 2px;">' + playersOnline + " / " + esc(maxPlayers) + "</div>" +
            "</div>" +
            '<div style="background: var(--bg-input); border: 1px solid var(--border-color); border-radius: 6px; padding: 6px 8px;">' +
              '<div style="font-size: 0.66rem; color: var(--text-dim); text-transform: uppercase;">' + esc(tr("hub.card_ram", null, "RAM")) + "</div>" +
              '<div style="font-weight: 700; color: var(--text-main); margin-top: 2px;">' + ramGb.toFixed(2) + " GB</div>" +
            "</div>" +
            '<div style="background: var(--bg-input); border: 1px solid var(--border-color); border-radius: 6px; padding: 6px 8px;">' +
              '<div style="font-size: 0.66rem; color: var(--text-dim); text-transform: uppercase;">' + esc(tr("hub.card_ports", null, "Puertos")) + "</div>" +
              '<div style="font-weight: 700; color: var(--accent-info); font-family: var(--font-mono); margin-top: 2px;">' + esc(serverPort) + "/" + esc(rconPort) + "</div>" +
            "</div>" +
          "</div>" +

          '<div class="hub-card-actions" style="flex-wrap: wrap; gap: 6px;">' +
            '<button type="button" class="btn btn-primary" data-hub-action="open" data-instance-id="' + safeId + '" style="padding: 6px 12px; font-size: 0.78rem;">' + esc(tr("hub.open_panel", null, "Abrir Panel →")) + "</button>" +
            powerButtons +
            editButton +
            deleteButton +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  async function loadHubCards(silent) {
    try {
      const res = await fetch("/api/instances", { cache: "no-store", credentials: "same-origin" });
      if (!res.ok) {
        if (!silent) notify("No se pudo cargar la lista de servidores (" + res.status + ").", "error");
        return state.instances;
      }
      const data = await res.json();
      state.instances = Array.isArray(data.instances) ? data.instances : [];
      state.suggestedPorts = data.suggested_ports || null;

      if (!state.instances.length) {
        state.activeInstanceId = "";
        try { localStorage.removeItem(STORAGE_KEY_INSTANCE); } catch (_) {}
        if (state.viewMode === "server") {
          enterHubView();
        }
      } else if (!findInstance(state.activeInstanceId)) {
        state.activeInstanceId = state.instances[0].id;
      }

      syncInstanceSelectOptions();
      syncSummaryKpis();
      renderHubCards();

      const activeInst = findInstance(state.activeInstanceId);
      updateHeaderAndBannerForInstance(activeInst);

      return state.instances;
    } catch (_) {
      if (!silent) notify("Error de red al cargar el Hub de servidores.", "error");
      return state.instances;
    }
  }

  async function runInstanceAction(instanceId, action, triggerBtn, instanceName) {
    if (!instanceId) return;
    const displayName = instanceName || instanceId;
    if (action === "stop" || action === "restart") {
      const confirmed = await askConfirm({
        title: action === "stop" ? "Detener Servidor" : "Reiniciar Servidor",
        message: action === "stop"
          ? '¿Deseas detener "' + displayName + '"? Se guardará el mundo antes de apagar.'
          : '¿Deseas reiniciar "' + displayName + '" ahora? Se guardará el progreso antes del reinicio.',
        confirmText: action === "stop" ? "Detener Servidor" : "Reiniciar Ahora",
        danger: action === "stop",
        warning: action === "restart"
      });
      if (!confirmed) return;
    }

    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.style.opacity = "0.55";
      triggerBtn.style.cursor = "not-allowed";
    }
    const startLabel = action === "start" ? "Iniciando" : action === "stop" ? "Deteniendo" : "Reiniciando";
    notify(startLabel + " " + displayName + "...", "info");

    try {
      const res = await fetch("/api/instances/" + encodeURIComponent(instanceId) + "/" + action, {
        method: "POST",
        credentials: "same-origin"
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.error || data.detail || data.message || ("No se pudo ejecutar '" + action + "' en " + displayName), "error");
      } else if (data.status === "INSTALLING" || data.installing) {
        notify(data.message || tr("hub.installing_started", null, "Instalando Palworld vía SteamCMD (2394010). Se iniciará automáticamente al completar."), "info");
      } else {
        const doneLabel = action === "start" ? "iniciado" : action === "stop" ? "detenido" : "reiniciándose";
        notify("Servidor " + displayName + " " + doneLabel + ".", "success");
      }
    } catch (_) {
      notify("Error al comunicarse con el servidor para '" + action + "'.", "error");
    } finally {
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.style.opacity = "";
        triggerBtn.style.cursor = "";
      }
      await loadHubCards(true);
    }
  }

  async function startAllInstances() {
    notify("Iniciando todos los servidores...", "info");
    try {
      const res = await fetch("/api/instances/start-all", { method: "POST", credentials: "same-origin" });
      if (!res.ok) {
        notify("No se pudo ejecutar inicio masivo.", "error");
      } else {
        notify("Solicitud de inicio masivo enviada.", "success");
      }
    } catch (_) {
      notify("Error de red al iniciar todos los servidores.", "error");
    }
    await loadHubCards(true);
  }

  async function stopAllInstances() {
    const confirmed = await askConfirm({
      title: "Detener Todos los Servidores",
      message: "¿Deseas detener todas las instancias activas de Palworld?",
      confirmText: "Detener Todo",
      danger: true
    });
    if (!confirmed) return;
    notify("Deteniendo todos los servidores...", "info");
    try {
      const res = await fetch("/api/instances/stop-all", { method: "POST", credentials: "same-origin" });
      if (!res.ok) {
        notify("No se pudo ejecutar detención masiva.", "error");
      } else {
        notify("Solicitud de detención masiva enviada.", "success");
      }
    } catch (_) {
      notify("Error de red al detener todos los servidores.", "error");
    }
    await loadHubCards(true);
  }

  async function deleteInstanceFromHub(instanceId, instanceName) {
    if (!instanceId) return;
    const confirmed = await askConfirm({
      title: "Eliminar Servidor",
      message: '¿Seguro que deseas eliminar la instancia "' + (instanceName || instanceId) + '"?',
      confirmText: "Eliminar",
      danger: true
    });
    if (!confirmed) return;

    try {
      const res = await fetch("/api/instances/" + encodeURIComponent(instanceId), {
        method: "DELETE",
        credentials: "same-origin"
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.detail || data.error || "No se pudo eliminar la instancia.", "error");
        return;
      }
      notify("Servidor eliminado correctamente.", "success");
      if (state.activeInstanceId === instanceId) {
        state.activeInstanceId = "";
        try { localStorage.removeItem(STORAGE_KEY_INSTANCE); } catch (_) {}
      }
      await loadHubCards(true);
    } catch (_) {
      notify("Error de red al eliminar la instancia.", "error");
    }
  }

  function enterHubView(targetTab) {
    const shell = getShell();
    state.viewMode = "hub";
    try {
      localStorage.setItem(STORAGE_KEY_VIEW, "hub");
    } catch (_) {}

    if (shell) {
      shell.setAttribute("data-view-mode", "hub");
    }
    updateNavGroupsVisibility("hub");

    if (window.PwShell && typeof window.PwShell.setViewMode === "function" && !state.isSyncingMode) {
      state.isSyncingMode = true;
      try {
        window.PwShell.setViewMode("hub", targetTab || "instances");
      } finally {
        state.isSyncingMode = false;
      }
    } else {
      loadHubCards(true);
    }
  }

  function enterServerView(instanceId, targetTab) {
    const shell = getShell();
    const fallbackId = state.instances.length ? state.instances[0].id : "";
    const targetId = instanceId || state.activeInstanceId || (shell && shell.getAttribute("data-active-instance")) || fallbackId;
    if (!targetId) {
      enterHubView();
      return;
    }
    state.activeInstanceId = targetId;
    state.viewMode = "server";
    setActiveInstanceCookie(targetId);

    try {
      localStorage.setItem(STORAGE_KEY_INSTANCE, targetId);
      localStorage.setItem(STORAGE_KEY_VIEW, "server");
    } catch (_) {}

    if (shell) {
      shell.setAttribute("data-active-instance", targetId);
      shell.setAttribute("data-view-mode", "server");
    }
    updateNavGroupsVisibility("server");

    const inst = findInstance(targetId);
    if (inst) {
      updateHeaderAndBannerForInstance(inst);
    } else {
      const select = document.getElementById("pw-server-select");
      if (select) select.value = targetId;
    }

    if (window.PwShell && typeof window.PwShell.setViewMode === "function" && !state.isSyncingMode) {
      state.isSyncingMode = true;
      try {
        window.PwShell.setViewMode("server", targetTab || "console");
      } finally {
        state.isSyncingMode = false;
      }
    }
  }

  function copyConnectLink(portOverride, publicAddrOverride) {
    const connectBox = document.getElementById("header-connect-box");
    const activeInst = findInstance(state.activeInstanceId);
    const pubAddr =
      (publicAddrOverride && String(publicAddrOverride).trim()) ||
      (activeInst && activeInst.public_address && String(activeInst.public_address).trim()) ||
      (connectBox && (connectBox.getAttribute("data-public-address") || "").trim()) ||
      "";
    const sPort =
      portOverride ||
      (activeInst && activeInst.server_port) ||
      (connectBox && connectBox.getAttribute("data-server-port")) ||
      "8211";
    const addr = pubAddr || (getHost() + ":" + sPort);

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(addr).then(function () {
        notify("Dirección copiada: " + addr, "success");
      }).catch(function () {
        notify("Dirección: " + addr, "info");
      });
    } else if (window.PwShell && typeof window.PwShell.copyConnectLink === "function") {
      window.PwShell.copyConnectLink();
      notify("Dirección copiada: " + addr, "success");
    } else {
      notify("Dirección: " + addr, "info");
    }
    return addr;
  }

  function computeSuggestedPorts() {
    if (state.suggestedPorts) {
      return state.suggestedPorts;
    }
    if (!state.instances.length) {
      return { server_port: 8211, query_port: 27015, rcon_port: 25575, rest_api_port: 8212 };
    }
    const used = new Set();
    state.instances.forEach(function (it) {
      ["server_port", "query_port", "rcon_port", "rest_api_port"].forEach(function (k) {
        if (it[k]) used.add(Number(it[k]));
      });
    });
    function nextFree(start, step) {
      let p = start;
      while (used.has(p) && p < 65530) p += step;
      used.add(p);
      return p;
    }
    return {
      server_port: nextFree(8211, 2),
      query_port: nextFree(27015, 1),
      rcon_port: nextFree(25575, 1),
      rest_api_port: nextFree(8212, 2)
    };
  }

  function openAddInstanceModal() {
    const modal = document.getElementById("modal-add-instance");
    if (!modal) return;
    const ports = computeSuggestedPorts();
    const nameEl = document.getElementById("add-inst-name");
    const portEl = document.getElementById("add-inst-port");
    const pubAddrEl = document.getElementById("add-inst-public-address");
    const playersEl = document.getElementById("add-inst-players");
    if (nameEl) nameEl.value = "";
    if (portEl) portEl.value = String(ports.server_port);
    if (pubAddrEl) pubAddrEl.value = "";
    if (playersEl) playersEl.value = "32";
    modal.style.display = "flex";
    if (nameEl) setTimeout(function () { nameEl.focus(); }, 30);
  }

  function closeAddInstanceModal() {
    const modal = document.getElementById("modal-add-instance");
    if (modal) modal.style.display = "none";
  }

  async function submitAddInstance(ev) {
    if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
    const name = (document.getElementById("add-inst-name")?.value || "").trim();
    if (!name) {
      notify("Ingresa un nombre para el servidor.", "warning");
      return;
    }
    const payload = {
      name: name,
      map: "Palpagos",
      server_port: Number(document.getElementById("add-inst-port")?.value || 8211),
      public_address: (document.getElementById("add-inst-public-address")?.value || "").trim(),
      max_players: Number(document.getElementById("add-inst-players")?.value || 32)
    };

    const btn = document.getElementById("btn-add-inst-submit");
    if (btn) btn.disabled = true;
    try {
      const res = await fetch("/api/instances", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.detail || data.error || "No se pudo crear el servidor.", "error");
        return;
      }
      notify(tr("hub.create_saved", null, "Servidor creado correctamente."), "success");
      closeAddInstanceModal();
      await loadHubCards(true);
    } catch (_) {
      notify("Error de red al crear el servidor.", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function updatePlayitComposeSnippet() {
    const snippetEl = document.getElementById("edit-playit-compose-snippet");
    if (!snippetEl) return;
    const id = (document.getElementById("edit-inst-id")?.value || "").trim();
    const inst = id ? findInstance(id) : null;
    const g = Number(document.getElementById("edit-inst-server-port")?.value || (inst && inst.server_port) || 8211);
    snippetEl.textContent = `- "${g}:${g}/udp"     # Juego Palworld`;
  }

  function openEditModal(instanceId) {
    const inst = findInstance(instanceId);
    const modal = document.getElementById("modal-edit-instance");
    if (!inst || !modal) return;
    document.getElementById("edit-inst-id").value = inst.id;
    document.getElementById("edit-inst-name").value = inst.name || "";
    document.getElementById("edit-inst-server-port").value = inst.server_port || 8211;
    const pubAddrEl = document.getElementById("edit-inst-public-address");
    if (pubAddrEl) pubAddrEl.value = inst.public_address || "";
    document.getElementById("edit-inst-max-players").value = inst.max_players || 32;
    const cpuEl = document.getElementById("edit-inst-cpu-limit");
    const memEl = document.getElementById("edit-inst-mem-limit-gb");
    const diskEl = document.getElementById("edit-inst-disk-quota-gb");
    if (cpuEl) cpuEl.value = inst.cpu_limit ? String(inst.cpu_limit) : "";
    if (memEl) memEl.value = inst.mem_limit_gb ? String(inst.mem_limit_gb) : "";
    if (diskEl) diskEl.value = inst.disk_quota_gb ? String(inst.disk_quota_gb) : "";
    updatePlayitComposeSnippet();
    modal.style.display = "flex";
  }

  function openEditActiveModal() {
    const targetId = state.activeInstanceId || (state.instances[0] && state.instances[0].id);
    if (targetId) openEditModal(targetId);
  }

  function closeEditModal() {
    const modal = document.getElementById("modal-edit-instance");
    if (modal) modal.style.display = "none";
  }

  async function submitEditForm(ev) {
    ev.preventDefault();
    const id = (document.getElementById("edit-inst-id").value || "").trim();
    if (!id) return;
    const cpuRaw = (document.getElementById("edit-inst-cpu-limit")?.value || "").trim();
    const memRaw = (document.getElementById("edit-inst-mem-limit-gb")?.value || "").trim();
    const diskRaw = (document.getElementById("edit-inst-disk-quota-gb")?.value || "").trim();
    const payload = {
      name: (document.getElementById("edit-inst-name").value || "").trim(),
      server_port: Number(document.getElementById("edit-inst-server-port").value),
      public_address: (document.getElementById("edit-inst-public-address")?.value || "").trim(),
      max_players: Number(document.getElementById("edit-inst-max-players").value),
      cpu_limit: cpuRaw === "" ? 0 : Number(cpuRaw),
      mem_limit_gb: memRaw === "" ? 0 : Number(memRaw),
      disk_quota_gb: diskRaw === "" ? 0 : Number(diskRaw)
    };

    const btn = document.getElementById("btn-edit-inst-save");
    if (btn) btn.disabled = true;
    try {
      const res = await window.fetch("/api/instances/" + encodeURIComponent(id), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.detail || data.error || "No se pudo guardar la instancia.", "error");
        return;
      }
      notify(tr("hub.edit_saved", null, "Servidor actualizado correctamente."), "success");
      closeEditModal();
      await loadHubCards(true);
    } catch (_) {
      notify("Error de red al guardar la instancia.", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function installOrUpdateSteamCmd() {
    const confirmed = await askConfirm({
      title: tr("hub.steamcmd_title", null, "Instalar / Actualizar Palworld (SteamCMD)"),
      message: tr("hub.steamcmd_confirm", null, "¿Deseas instalar o validar los binarios de Palworld Dedicated Server (AppID 2394010) usando SteamCMD? Si hay servidores activos, deténlos primero para evitar bloqueos."),
      confirmText: tr("hub.steamcmd_run", null, "Ejecutar SteamCMD"),
      warning: true
    });
    if (!confirmed) return;

    const btn = document.getElementById("btn-hub-steamcmd");
    if (btn) btn.disabled = true;
    notify(tr("hub.steamcmd_started", null, "Iniciando instalación/actualización vía SteamCMD (2394010)..."), "info");
    try {
      const res = await fetch("/api/server/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ validate: true })
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok || data.success === false) {
        notify(data.detail || data.message || "Error al ejecutar SteamCMD.", "error");
      } else {
        notify(data.message || tr("hub.steamcmd_done", null, "Proceso de SteamCMD completado."), "success");
      }
    } catch (_) {
      notify("Error de red al comunicar con SteamCMD.", "error");
    } finally {
      if (btn) btn.disabled = false;
      await loadHubCards(true);
    }
  }

  function bindGridEvents() {
    const grid = document.getElementById("pw-instances-grid");
    if (!grid || grid.dataset.hubBound === "1") return;
    grid.dataset.hubBound = "1";

    grid.addEventListener("click", function (ev) {
      const btn = ev.target.closest("[data-hub-action]");
      if (!btn) return;
      const action = btn.getAttribute("data-hub-action");
      const instId = btn.getAttribute("data-instance-id");

      if (action === "open") {
        enterServerView(instId);
      } else if (action === "start" || action === "stop" || action === "restart") {
        runInstanceAction(instId, action, btn, btn.getAttribute("data-instance-name"));
      } else if (action === "edit") {
        openEditModal(instId);
      } else if (action === "delete") {
        deleteInstanceFromHub(instId, btn.getAttribute("data-instance-name"));
      } else if (action === "copy") {
        copyConnectLink(btn.getAttribute("data-server-port"), btn.getAttribute("data-public-address"));
      }
    });
  }

  function hydrateInitialState() {
    const shell = getShell();
    if (shell) {
      state.activeInstanceId = shell.getAttribute("data-active-instance") || "";
      state.viewMode = shell.getAttribute("data-view-mode") || "hub";
    }

    const savedInstance = (function () {
      try { return localStorage.getItem(STORAGE_KEY_INSTANCE); } catch (_) { return null; }
    })();
    if (savedInstance) {
      state.activeInstanceId = savedInstance;
      if (shell) shell.setAttribute("data-active-instance", savedInstance);
    }

    updateNavGroupsVisibility(state.viewMode);
  }

  function startHubPolling() {
    if (state.pollTimer) return;
    state.pollTimer = window.setInterval(function () {
      if (document.hidden || state.viewMode !== "hub") return;
      const instPane = document.getElementById("tab-instances");
      if (instPane && !instPane.classList.contains("active")) return;
      loadHubCards(true);
    }, 4000);
  }

  function stopHubPolling() {
    if (state.pollTimer) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function initHub() {
    hydrateInitialState();
    bindGridEvents();

    const editForm = document.getElementById("form-edit-instance");
    if (editForm && editForm.dataset.hubBound !== "1") {
      editForm.dataset.hubBound = "1";
      editForm.addEventListener("submit", submitEditForm);
      const editPortEl = document.getElementById("edit-inst-server-port");
      if (editPortEl) editPortEl.addEventListener("input", updatePlayitComposeSnippet);
      const copyPortsBtn = document.getElementById("btn-copy-playit-ports");
      if (copyPortsBtn && copyPortsBtn.dataset.hubBound !== "1") {
        copyPortsBtn.dataset.hubBound = "1";
        copyPortsBtn.addEventListener("click", function () {
          const snippetEl = document.getElementById("edit-playit-compose-snippet");
          const txt = snippetEl ? snippetEl.textContent : "";
          if (!txt) return;
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(txt).then(function () {
              notify("Puertos Docker Compose copiados al portapapeles.", "success");
            }).catch(function () {});
          }
        });
      }
    }

    window.addEventListener("pw:view-mode-change", function (ev) {
      const nextMode = (ev && ev.detail && ev.detail.mode === "hub") ? "hub" : "server";
      state.viewMode = nextMode;
      updateNavGroupsVisibility(nextMode);
      if (nextMode === "hub") {
        loadHubCards(true);
        startHubPolling();
      } else {
        stopHubPolling();
      }
    });

    window.addEventListener("pw:language_changed", function () {
      syncSummaryKpis(true);
      renderHubCards();
    });

    loadHubCards(true);
    if (state.viewMode === "hub") {
      startHubPolling();
    }
  }

  window.PwHub = {
    init: initHub,
    refresh: function () { return loadHubCards(false); },
    loadHubCards: loadHubCards,
    setSearchQuery: function (q) {
      state.searchQuery = String(q || "");
      renderHubCards();
    },
    filterCards: function (q) {
      state.searchQuery = String(q || "");
      renderHubCards();
    },
    enterHubView: enterHubView,
    enterServerView: enterServerView,
    copyConnectLink: copyConnectLink,
    openAddInstanceModal: openAddInstanceModal,
    closeAddInstanceModal: closeAddInstanceModal,
    submitAddInstance: submitAddInstance,
    openEditModal: openEditModal,
    openEditActiveModal: openEditActiveModal,
    closeEditModal: closeEditModal,
    installOrUpdateSteamCmd: installOrUpdateSteamCmd,
    getActiveInstance: function () { return findInstance(state.activeInstanceId); },
    startAllInstances: startAllInstances,
    stopAllInstances: stopAllInstances,
    getState: function () { return state; }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initHub);
  } else {
    initHub();
  }
})(window, document);
