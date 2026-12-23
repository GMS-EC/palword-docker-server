// Palworld Console & Controls Script
const Console = {
  socket: null,
  history: [],
  historyIndex: -1,
  maxLogs: 1500,
  reconnectDelay: 3000,
  followEnabled: true,
  userScrolledAway: false,

  _t(key, fallback) {
    if (typeof I18n !== 'undefined' && I18n.t) return I18n.t(key, fallback);
    return (fallback !== undefined ? fallback : key);
  },

  _fmt(key, args, fallback) {
    if (typeof I18n !== 'undefined' && I18n.fmt) return I18n.fmt(key, args || [], fallback);
    let text = (fallback !== undefined ? fallback : key);
    (args || []).forEach((value, i) => {
      text = String(text).split(`{${i}}`).join(value);
    });
    return text;
  },

  init() {
    if (this._initialized) return;
    this._initialized = true;
    // Consume pre-hydrated state immediately to prevent any flash or delay
    if (window.__INITIAL_STATS__) {
      this.updateStatusUI(window.__INITIAL_STATS__.status);
      this.updateStatsUI(window.__INITIAL_STATS__);
      this.checkInstalled(window.__INITIAL_STATS__);
    }

    this.setupWebSocket();
    this.setupEvents();
    this.setupAutoScroll();
    this.pollStatus();

    // Periodic polling to keep stats, RAM/CPU bars, and server state synced
    if (this._statusTimer) clearInterval(this._statusTimer);
    this._statusTimer = setInterval(() => this.pollStatus(), 3000);

    window.addEventListener('pw:language_changed', () => {
      if (this.lastStats) this.updateStatsUI(this.lastStats);
      if (this.lastTps !== undefined && this.lastTps !== null) {
        this.updateTpsUI(this.lastTps);
      } else {
        this.updateTpsUI(null);
      }
      this.refreshCrashAlert();
      this.updateAutoScrollToggle();
    });
  },

  setupAutoScroll() {
    const body = document.getElementById('terminal-content');
    const toggle = document.getElementById('btn-auto-scroll');
    const jump = document.getElementById('terminal-jump-bottom');

    if (body) body.addEventListener('scroll', () => this.handleTerminalScroll(), { passive: true });
    if (jump) jump.addEventListener('click', () => this.jumpToBottom());

    this.followEnabled = true;
    this.userScrolledAway = false;
    this.updateAutoScrollToggle();
    if (toggle) {
      toggle.addEventListener('click', () => {
        this.followEnabled = !this.followEnabled;
        this.updateAutoScrollToggle();
        if (this.followEnabled) this.jumpToBottom();
      });
    }
  },

  updateAutoScrollToggle() {
    const toggle = document.getElementById('btn-auto-scroll');
    const dot = document.getElementById('btn-auto-scroll-dot');
    const onTitle = (typeof I18n !== 'undefined' && I18n.t)
      ? I18n.t(this.followEnabled ? 'console_autoscroll_on' : 'console_autoscroll_off')
      : (this.followEnabled ? 'Auto-scroll activado: haz clic para pausar' : 'Auto-scroll pausado: haz clic para activar');
    if (toggle) {
      toggle.style.borderColor = this.followEnabled ? '#2ea043' : '#30363d';
      toggle.style.color = this.followEnabled ? '#3fb950' : '#8b949e';
      toggle.title = onTitle;
    }
    if (dot) dot.style.background = this.followEnabled ? '#3fb950' : '#6e7681';
  },

  handleTerminalScroll() {
    const body = document.getElementById('terminal-content');
    if (!body) return;
    const nearBottom = (body.scrollHeight - body.scrollTop - body.clientHeight) < 48;
    this.userScrolledAway = !nearBottom;
    const jump = document.getElementById('terminal-jump-bottom');
    if (jump) jump.style.display = nearBottom ? 'none' : 'flex';
  },

  jumpToBottom() {
    const body = document.getElementById('terminal-content');
    if (!body) return;
    body.scrollTop = body.scrollHeight;
    this.userScrolledAway = false;
    const jump = document.getElementById('terminal-jump-bottom');
    if (jump) jump.style.display = 'none';
  },

  _wasConnected: false,

  setupWebSocket() {
    if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
      return;
    }

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws/console`;

    try {
      this.socket = new WebSocket(wsUrl);
    } catch (err) {
      console.warn("Error creating WebSocket:", err);
      return;
    }

    this.socket.onopen = () => {
      this._wasConnected = true;
      this.reconnectDelay = 3000;
      this.appendTerminalLine(this._t('t_console_ws_connected', '[Palworld] Conectado al flujo de consola en vivo.'));
    };

    this.socket.onmessage = (event) => {
      try {
        let msg;
        try {
          msg = JSON.parse(event.data);
        } catch (_) {
          msg = { type: 'log', data: event.data };
        }
        if (typeof msg === 'string') {
          msg = { type: 'log', data: msg };
        }

        if (msg.type === 'init') {
          if (this.lastStats && msg.is_installed !== undefined) {
            this.lastStats.is_installed = msg.is_installed;
          }
          this.updateStatusUI(msg.status);
          const body = document.getElementById('terminal-content');
          if (body) body.innerHTML = '';
          (msg.history || []).forEach(line => this.appendTerminalLine(line));
        } else if (msg.type === 'log') {
          this.appendTerminalLine(msg.data);
        } else if (msg.type === 'status') {
          if (this.lastStats && msg.is_installed !== undefined) {
            this.lastStats.is_installed = msg.is_installed;
          }
          this.updateStatusUI(msg.status);
        } else if (msg.type === 'eula_required') {
          App.openEulaModal();
        } else if (msg.type === 'crash_diagnostics') {
          this.showCrashAlert(msg.data);
        } else if (msg.type === 'stats') {
          this.updateStatsUI(msg.data);
          this.checkInstalled(msg.data);
        } else if (msg.data) {
          this.appendTerminalLine(msg.data);
        }
      } catch (e) {
        console.error("Error parsing WS message:", e);
      }
    };

    this.socket.onclose = (event) => {
      if (event && (event.code === 4003 || event.code === 4403)) {
        this._wasConnected = false;
        this.appendTerminalLine(this._t('console_forbidden', '[Palworld] Acceso denegado a la consola (permiso requerido).'));
        return;
      }
      if (event && (event.code === 4001 || event.code === 1008)) {
        if (typeof App !== 'undefined' && App.handleSessionExpired) {
          App.handleSessionExpired();
        } else {
          window.location.href = '/login?expired=1';
        }
        return;
      }

      // Only print disconnection alert if we were previously connected, avoiding reconnect spam
      if (this._wasConnected) {
        const lostMsg = this._t('console_reconnecting', '[Palworld] Conexión perdida con la consola. Reconectando...');
        this.appendTerminalLine(lostMsg);
        this._wasConnected = false;
      }

      // Exponential backoff (3s -> 60s) so a long outage doesn't hammer the server.
      const delay = this.reconnectDelay;
      this.reconnectDelay = Math.min(60000, this.reconnectDelay * 2);
      setTimeout(() => this.setupWebSocket(), delay);
    };
  },

  setupEvents() {
    const input = document.getElementById('terminal-cmd-input');
    if (input) {
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          this.sendCurrentCommand();
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          if (this.history.length > 0) {
            if (this.historyIndex === -1) this.historyIndex = this.history.length - 1;
            else if (this.historyIndex > 0) this.historyIndex--;
            input.value = this.history[this.historyIndex] || '';
          }
        } else if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (this.historyIndex !== -1) {
            if (this.historyIndex < this.history.length - 1) {
              this.historyIndex++;
              input.value = this.history[this.historyIndex];
            } else {
              this.historyIndex = -1;
              input.value = '';
            }
          }
        }
      });
    }

    // Button controls
    const btnStart = document.getElementById('btn-start');
    const btnStop = document.getElementById('btn-stop');
    const btnRestart = document.getElementById('btn-restart');
    const btnKill = document.getElementById('btn-kill');

    if (btnStart) btnStart.addEventListener('click', () => this.serverAction('start'));
    if (btnStop) btnStop.addEventListener('click', () => this.serverAction('stop'));
    if (btnRestart) btnRestart.addEventListener('click', () => this.serverAction('restart'));
    if (btnKill) btnKill.addEventListener('click', async () => {
      const ok = await App.confirm({
        title: this._t('t_console_kill_confirm_title', 'Forzar Apagado Inmediato (Kill)'),
        message: this._t('t_console_kill_confirm_msg', '¿Confirmas forzar el apagado inmediato (Kill) del servidor?\n\nSe terminará cualquier proceso del servidor de Palworld inmediatamente y se liberarán los bloqueos de disco.'),
        confirmText: this._t('t_console_kill_confirm_btn', 'Forzar Apagado'),
        danger: true
      });
      if (ok) {
        this.serverAction('kill');
      }
    });

    // Clear console button
    const btnClear = document.getElementById('btn-clear-console');
    if (btnClear) {
      btnClear.addEventListener('click', () => {
        const body = document.getElementById('terminal-content');
        if (body) body.innerHTML = '';
      });
    }
  },

  sendCurrentCommand() {
    const input = document.getElementById('terminal-cmd-input');
    if (!input) return;
    const cmd = input.value.trim();
    if (!cmd) return;

    this.sendCommand(cmd);
    this.history.push(cmd);
    // Bound the in-memory command history of long-lived panel sessions.
    if (this.history.length > 100) this.history.shift();
    this.historyIndex = -1;
    input.value = '';
  },

  sendCommand(cmd) {
    if (this.socket && this.socket.readyState === WebSocket.OPEN) {
      this.socket.send(JSON.stringify({ type: 'command', command: cmd }));
    } else {
      // Fallback via HTTP REST
      fetch('/api/server/command', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ command: cmd })
      });
    }
  },

  async serverAction(action) {
    if (action === 'start') {
      try {
        const eRes = await fetch('/api/server/eula');
        if (eRes.ok) {
          const eData = await eRes.json();
          if (!eData.accepted) {
            App.openEulaModal();
            return;
          }
        }
      } catch (e) {}
    }

    if (action === 'stop' || action === 'kill') {
      this.updateStatusUI('STOPPING');
    } else if (action === 'start') {
      const pendingInstall = this.lastStats && this.lastStats.is_installed === false;
      this.updateStatusUI(pendingInstall ? 'INSTALLING' : 'STARTING');
    } else if (action === 'restart') {
      this.updateStatusUI('STARTING');
    }

    try {
      const res = await fetch(`/api/server/${action}`, { method: 'POST' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status === 'error' || data.success === false) {
        const errMsg = data.detail || data.message || this._fmt('t_console_action_error', [action], `Error al ejecutar acción ${action}`);
        App.showToast(errMsg, res.status === 403 ? 'warning' : 'danger');
      } else if (data.status === 'INSTALLING' || data.installing) {
        this.updateStatusUI('INSTALLING');
        App.showToast(
          data.message || this._t('t_console_installing_toast', 'Instalando servidor de Palworld vía SteamCMD (2394010). Se iniciará automáticamente al terminar.'),
          'info'
        );
      } else {
        const labels = {
          start: this._t('toast_server_started', 'Servidor iniciado'),
          stop: this._t('toast_server_stopped', 'Detención completada'),
          restart: this._t('toast_server_restarted', 'Reinicio solicitado'),
          kill: this._t('toast_server_killed', 'Servidor finalizado forzadamente (Kill)')
        };
        App.showToast(labels[action] || this._fmt('t_console_action_success', [action], `Acción ${action} ejecutada`), 'success');
      }
      await this.pollStatus();
    } catch (e) {
      App.showToast(this._fmt('t_console_action_error', [action], `Error al ejecutar acción ${action}`), 'danger');
      await this.pollStatus();
    }
  },

  checkedInitialInstall: false,

  checkInstalled(stats) {
    if (!stats) return;
    this.checkedInitialInstall = true;
  },

  async pollStatus() {
    try {
      const res = await fetch('/api/server/status');
      if (res.ok) {
        const stats = await res.json();
        this.updateStatusUI(stats.status);
        this.updateStatsUI(stats);
        this.checkInstalled(stats);
      }
    } catch (e) {}
  },

  _resolveActiveInstanceId(stats) {
    if (stats && stats.instance_id) return stats.instance_id;
    if (this.lastStats && this.lastStats.instance_id) return this.lastStats.instance_id;
    if (window.PwHub && typeof window.PwHub.getActiveInstance === 'function') {
      const inst = window.PwHub.getActiveInstance();
      if (inst && inst.id) return inst.id;
    }
    const shell = document.getElementById('app-shell');
    return (shell && shell.getAttribute('data-active-instance')) || '';
  },

  updateStatusUI(status) {
    const normStatus = String(status || 'OFFLINE').toUpperCase();
    const pill = document.getElementById('status-pill');
    const text = document.getElementById('status-text');
    const btnStart = document.getElementById('btn-start');
    const btnStop = document.getElementById('btn-stop');
    const btnRestart = document.getElementById('btn-restart');
    const btnKill = document.getElementById('btn-kill');

    if (pill) {
      pill.className = `status-pill ${normStatus.toLowerCase()}`;
    }
    if (text) {
      text.textContent = normStatus;
    }

    const isInstalling = normStatus === 'INSTALLING';
    const isError = normStatus === 'ERROR';
    const isOffline = normStatus === 'OFFLINE' || normStatus === 'STOPPED' || isError;
    const isRunning = normStatus === 'RUNNING';
    const isStarting = normStatus === 'STARTING';
    const isStopping = normStatus === 'STOPPING';
    const isInstalled = !this.lastStats || this.lastStats.is_installed !== false;

    const mobDot = document.getElementById('banner-mob-dot');
    if (mobDot) {
      mobDot.className = `status-dot ${normStatus.toLowerCase()}`;
    }

    const topStatus = document.getElementById('top-server-status');
    if (topStatus) {
      let label = this._t('banner_status_offline', 'Apagado');
      if (isInstalling) label = this._t('banner_status_installing', 'Instalando...');
      else if (isRunning) label = this._t('banner_status_running', 'En Ejecución');
      else if (isStarting) label = this._t('banner_status_starting', 'Iniciando...');
      else if (isStopping) label = this._t('banner_status_stopping', 'Deteniendo...');
      else if (isError) label = this._t('banner_status_error', 'Error');
      else if (!isInstalled) label = this._t('banner_pending_install', 'Pendiente de instalación');
      topStatus.textContent = label;
      topStatus.className = `overview-val status-text-inline ${normStatus.toLowerCase()}`;
    }

    if (btnStart) btnStart.disabled = !isOffline || isInstalling;
    if (btnStop) btnStop.disabled = isOffline || isStopping || isInstalling;
    if (btnRestart) btnRestart.disabled = isOffline || isStopping || isInstalling;
    // Botón Kill siempre disponible como mecanismo de emergencia contra bloqueos o procesos huérfanos
    if (btnKill) btnKill.disabled = false;

    if (isStarting || isRunning || isInstalling) {
      this.hideCrashAlert();
    } else if (isOffline) {
      this.updateTpsUI(null);
      const pidBadge = document.getElementById('stat-pid-badge');
      if (pidBadge) {
        const iid = this._resolveActiveInstanceId(this.lastStats);
        pidBadge.textContent = iid ? `ID: ${iid}` : 'PID: --';
        pidBadge.style.color = iid ? '#79c0ff' : 'var(--text-muted)';
        pidBadge.style.borderColor = iid ? 'rgba(56, 139, 253, 0.35)' : 'var(--border-color)';
      }
      const topCpu = document.getElementById('top-server-cpu');
      if (topCpu) topCpu.textContent = '0.0 %';
      const statCpuVal = document.getElementById('stat-cpu-val');
      if (statCpuVal) statCpuVal.textContent = '0.0%';
      const statCpuBar = document.getElementById('stat-cpu-bar');
      if (statCpuBar) statCpuBar.style.width = '0%';
    }
  },

  updateStatsUI(stats) {
    if (!stats) return;

    // CPU (normalized to process usage)
    const cpuVal = document.getElementById('stat-cpu-val');
    const cpuBar = document.getElementById('stat-cpu-bar');
    const cpuPct = stats.cpu_percent !== undefined ? Number(stats.cpu_percent) : 0;
    if (cpuVal) cpuVal.textContent = `${cpuPct.toFixed(1)}%`;
    if (cpuBar) {
      cpuBar.style.width = `${Math.min(cpuPct, 100)}%`;
      cpuBar.className = cpuPct > 80 ? 'progress-bar-fill danger' : (cpuPct > 50 ? 'progress-bar-fill warning' : 'progress-bar-fill');
    }

    // Memory (relative to allocated server memory)
    const memVal = document.getElementById('stat-mem-val');
    const memBar = document.getElementById('stat-mem-bar');
    const assignedMem = stats.assigned_memory_mb || stats.assigned_ram_mb || 8192;
    const currentMem = stats.memory_mb !== undefined ? stats.memory_mb : (stats.current_ram_mb || 0);
    const memPct = stats.memory_percent !== undefined ? Number(stats.memory_percent) : (stats.ram_percent !== undefined ? Number(stats.ram_percent) : Math.round((currentMem / assignedMem) * 100));

    if (memVal) {
      if (assignedMem >= 1024) {
        memVal.textContent = `${(currentMem / 1024).toFixed(1)} GB / ${(assignedMem / 1024).toFixed(1)} GB (${memPct}%)`;
      } else {
        memVal.textContent = `${Math.round(currentMem)} MB / ${Math.round(assignedMem)} MB (${memPct}%)`;
      }
    }
    if (memBar) {
      memBar.style.width = `${Math.min(memPct, 100)}%`;
      memBar.className = memPct > 85 ? 'progress-bar-fill danger' : (memPct > 65 ? 'progress-bar-fill warning' : 'progress-bar-fill');
    }

    // Forward stats to Metrics tab for instant real-time synchronization
    if (typeof Metrics !== 'undefined' && Metrics.updateFromStats) {
      Metrics.updateFromStats(stats);
    }

    // Disk Usage
    const diskVal = document.getElementById('stat-disk-val');
    const diskBar = document.getElementById('stat-disk-bar');
    if (diskVal) {
      const usedMb = stats.disk_used_mb || 0;
      const limitMb = stats.disk_limit_mb || 10240;
      const diskPct = stats.disk_percent !== undefined ? Number(stats.disk_percent) : 0;
      const usedStr = usedMb >= 1024 ? `${(usedMb / 1024).toFixed(2)} GB` : `${Math.round(usedMb)} MB`;
      const limitStr = limitMb >= 1024 ? `${(limitMb / 1024).toFixed(1)} GB` : `${Math.round(limitMb)} MB`;
      diskVal.textContent = `${usedStr} / ${limitStr} (${diskPct}%)`;
      if (diskBar) {
        diskBar.style.width = `${Math.min(diskPct, 100)}%`;
        diskBar.className = diskPct > 85 ? 'progress-bar-fill danger' : (diskPct > 65 ? 'progress-bar-fill warning' : 'progress-bar-fill');
      }
    }

    // Server ID / PID Badge
    const pidBadge = document.getElementById('stat-pid-badge');
    if (pidBadge) {
      const iid = this._resolveActiveInstanceId(stats);
      if (stats.pid) {
        pidBadge.textContent = `PID: #${stats.pid}`;
        pidBadge.style.color = '#79c0ff';
        pidBadge.style.borderColor = 'rgba(56, 139, 253, 0.4)';
      } else if (iid) {
        pidBadge.textContent = `ID: ${iid}`;
        pidBadge.style.color = '#79c0ff';
        pidBadge.style.borderColor = 'rgba(56, 139, 253, 0.35)';
      } else {
        pidBadge.textContent = 'PID: --';
        pidBadge.style.color = 'var(--text-muted)';
        pidBadge.style.borderColor = 'var(--border-color)';
      }
    }

    // Top Overview 3-Column Banner (Reference Image Metrics)
    const topStatus = document.getElementById('top-server-status');
    const topStarted = document.getElementById('top-server-started');
    const topUptime = document.getElementById('top-server-uptime');
    const topTz = document.getElementById('top-server-timezone');
    const topCpu = document.getElementById('top-server-cpu');
    const topMem = document.getElementById('top-server-memory');
    const topPlayers = document.getElementById('top-server-players');
    const topName = document.getElementById('top-server-name');
    const topVersion = document.getElementById('top-server-version');
    const topMotd = document.getElementById('top-server-motd');

    this.lastStats = stats;
    if (topTz) topTz.textContent = stats.timezone || 'America/Guayaquil';

    const normStatus = String(stats.status || 'OFFLINE').toUpperCase();
    const isInstalling = normStatus === 'INSTALLING';
    const isError = normStatus === 'ERROR';
    const isOnline = normStatus === 'RUNNING';
    const isStarting = normStatus === 'STARTING';
    const isStopping = normStatus === 'STOPPING';

    if (topStatus) {
      let label = this._t('banner_status_offline', 'Apagado');
      if (isInstalling) label = this._t('banner_status_installing', 'Instalando...');
      else if (isOnline) label = this._t('banner_status_running', 'En línea');
      else if (isStarting) label = this._t('banner_status_starting', 'Iniciando...');
      else if (isStopping) label = this._t('banner_status_stopping', 'Deteniendo...');
      else if (isError) label = this._t('banner_status_error', 'Error');
      else if (!stats.is_installed) label = this._t('banner_pending_install', 'Pendiente de instalación');
      topStatus.textContent = label;
      topStatus.className = `overview-val status-text-inline ${normStatus.toLowerCase()}`;
    }

    const activeInst = (window.PwHub && typeof window.PwHub.getActiveInstance === 'function')
      ? window.PwHub.getActiveInstance()
      : null;
    const displayName = stats.server_name || (activeInst && activeInst.name) || 'Palworld Dedicated Server';
    const displayPort = stats.server_port || (activeInst && activeInst.server_port) || 8211;
    const displayMaxPlayers = stats.max_players || (activeInst && activeInst.max_players) || 32;

    if (topName) topName.textContent = displayName;
    if (topStarted) topStarted.textContent = stats.started_at_str || this._t('t_console_not_started', 'No iniciado');
    if (topUptime) {
      if (typeof I18n !== 'undefined' && I18n.formatUptime && stats.uptime_seconds !== undefined && stats.uptime_seconds !== null && Number(stats.uptime_seconds) > 0) {
        topUptime.textContent = I18n.formatUptime(Number(stats.uptime_seconds));
      } else {
        topUptime.textContent = stats.uptime_formatted || this._t('t_console_not_started', 'No iniciado');
      }
    }
    if (topCpu) topCpu.textContent = `${cpuPct.toFixed(1)} %`;
    if (topMem) {
      const curGb = (currentMem / 1024).toFixed(1);
      const maxGb = assignedMem > 0 ? (assignedMem / 1024).toFixed(1) : '8.0';
      topMem.textContent = `${curGb}GB / ${maxGb}GB`;
    }
    if (topPlayers) {
      topPlayers.textContent = `${stats.online_players || 0} / ${displayMaxPlayers}`;
    }
    if (topVersion) {
      topVersion.textContent = `${displayPort} UDP`;
    }
    if (topMotd) topMotd.textContent = stats.motd || this._t('t_console_motd_default', 'Palworld Dedicated Server');
    const topCrossplay = document.getElementById('top-server-crossplay');
    if (topCrossplay) {
      const rawCp = stats.crossplay_platforms || (stats.ini_settings && stats.ini_settings.CrossplayPlatforms) || '';
      const rawStr = String(rawCp).toLowerCase();
      const isEnabled = rawStr.includes('xbox') || rawStr.includes('ps5') || rawStr.includes('mac') || rawStr === 'true' || rawStr === 'activado' || rawStr === 'habilitado' || rawStr.includes('steam / xbox');
      if (isEnabled) {
        topCrossplay.textContent = this._t('banner_crossplay_enabled', 'Habilitado');
        topCrossplay.style.color = '#3fb950';
      } else {
        topCrossplay.textContent = this._t('banner_crossplay_disabled', 'Desactivado');
        topCrossplay.style.color = 'var(--text-dim)';
      }
    }

    // Update mobile overview bar if present
    const mobDot = document.getElementById('banner-mob-dot');
    if (mobDot && stats) {
      const st = (stats.status || 'offline').toLowerCase();
      mobDot.className = `status-dot ${st}`;
    }
  },

  escapeHtml(str) {
    return str
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  },

  convertAnsiToHtml(text) {
    let html = this.escapeHtml(text);
    // Simple ANSI regex replacement
    html = html
      .replace(/\u001b\[0;31;1m/g, '<span style="color:#ef4444;font-weight:bold;">')
      .replace(/\u001b\[0;32;1m/g, '<span style="color:#10b981;font-weight:bold;">')
      .replace(/\u001b\[0;33;1m/g, '<span style="color:#f59e0b;font-weight:bold;">')
      .replace(/\u001b\[0;34;1m/g, '<span style="color:#3b82f6;font-weight:bold;">')
      .replace(/\u001b\[0;35;1m/g, '<span style="color:#a855f7;font-weight:bold;">')
      .replace(/\u001b\[0;36;1m/g, '<span style="color:#06b6d4;font-weight:bold;">')
      .replace(/\u001b\[0;37;1m/g, '<span style="color:#f3f4f6;font-weight:bold;">')
      .replace(/\u001b\[m/g, '</span>')
      .replace(/\u001b\[0m/g, '</span>')
      .replace(/\u001b\[.*?m/g, ''); // strip remaining ansi codes

    return html;
  },

  appendTerminalLine(rawLine) {
    const container = document.getElementById('terminal-content');
    if (!container) return;

    const lineElem = document.createElement('div');
    lineElem.innerHTML = this.convertAnsiToHtml(rawLine);
    container.appendChild(lineElem);

    // Limit elements to prevent memory leak in long running tabs
    while (container.childNodes.length > this.maxLogs) {
      container.removeChild(container.firstChild);
    }

    // Auto-scroll: follow the tail only while enabled and the user hasn't scrolled up.
    if (this.followEnabled && !this.userScrolledAway) {
      container.scrollTop = container.scrollHeight;
    }
  },

  updateTpsUI(tps) {
    // Leftover Minecraft TPS metric removed for Palworld
  },

  showCrashAlert(diag) {
    this.lastCrashDiag = diag || null;
    const alertBox = document.getElementById('console-crash-alert');
    const alertText = document.getElementById('console-crash-text');
    if (alertBox) alertBox.style.display = 'flex';
    this.renderCrashAlertText(alertText);
    App.showToast(this._fmt('t_console_crash_toast', [diag.title || this._t('t_console_crash_title_default', 'Caída inesperada')], `El servidor se detuvo: ${diag.title || 'Caída inesperada'}`), 'danger');
  },

  refreshCrashAlert() {
    const alertBox = document.getElementById('console-crash-alert');
    if (!alertBox || alertBox.style.display === 'none') return;
    this.renderCrashAlertText(document.getElementById('console-crash-text'));
  },

  renderCrashAlertText(alertText) {
    if (!alertText) return;
    alertText.textContent = '';
    const strong = document.createElement('strong');
    strong.textContent = this._t('t_console_crash_alert', '¡Alerta de Caída! ');
    alertText.appendChild(strong);
    const diag = this.lastCrashDiag || {};
    alertText.appendChild(document.createTextNode(`${diag.title || this._t('t_console_crash_unknown', 'Error no controlado')}: ${diag.cause || ''}`));
  },

  hideCrashAlert() {
    const alertBox = document.getElementById('console-crash-alert');
    if (alertBox) {
      alertBox.style.display = 'none';
    }
  },

  openDiagnosticsModal() {
    const modal = document.getElementById('modal-diagnostics');
    if (modal) {
      modal.classList.add('open');
      this.loadDiagnostics();
    }
  },

  closeDiagnosticsModal() {
    const modal = document.getElementById('modal-diagnostics');
    if (modal) modal.classList.remove('open');
  },

  async loadDiagnostics() {
    const loading = document.getElementById('diag-loading');
    const results = document.getElementById('diag-results');
    const alertBox = document.getElementById('diag-alert-box');
    const title = document.getElementById('diag-title');
    const cause = document.getElementById('diag-cause');
    const reco = document.getElementById('diag-recommendation');
    const excerptContainer = document.getElementById('diag-excerpt-container');
    const excerpt = document.getElementById('diag-excerpt');
    const source = document.getElementById('diag-source');

    if (loading) loading.style.display = 'block';
    if (results) results.style.display = 'none';

    try {
      const res = await fetch('/api/diagnostics/analyze');
      const data = await res.json();

      if (loading) loading.style.display = 'none';
      if (results) results.style.display = 'block';

      if (data.has_issue) {
        if (alertBox) {
          alertBox.style.borderLeftColor = data.severity === 'critical' ? '#f85149' : '#d29922';
          alertBox.style.background = data.severity === 'critical' ? 'rgba(248, 81, 73, 0.1)' : 'rgba(210, 153, 34, 0.1)';
        }
        if (title) {
          title.textContent = data.title;
          title.style.color = data.severity === 'critical' ? '#f85149' : '#e3b341';
        }
        if (cause) cause.textContent = data.cause;
        if (reco) reco.textContent = data.recommendation;

        if (data.excerpt && data.excerpt.trim()) {
          if (excerptContainer) excerptContainer.style.display = 'block';
          if (excerpt) excerpt.textContent = data.excerpt;
          if (source) source.textContent = data.source || 'latest.log';
        } else {
          if (excerptContainer) excerptContainer.style.display = 'none';
        }
      } else {
        if (alertBox) {
          alertBox.style.borderLeftColor = '#3fb950';
          alertBox.style.background = 'rgba(46, 160, 67, 0.1)';
        }
        if (title) {
          title.textContent = data.title || this._t('t_console_diag_no_issue', 'Sin problemas detectados');
          title.style.color = '#3fb950';
        }
        if (cause) cause.textContent = data.message || this._t('t_console_diag_ok_message', 'El servidor opera con normalidad.');
        if (reco) reco.textContent = data.recommendation || this._t('t_console_diag_ok_reco', 'Todo en orden.');
        if (excerptContainer) excerptContainer.style.display = 'none';
      }
    } catch (err) {
      if (loading) loading.style.display = 'none';
      if (results) results.style.display = 'block';
      if (title) title.textContent = this._t('t_console_diag_err_analysis', 'Error al ejecutar análisis');
      if (cause) cause.textContent = err.message || this._t('t_console_diag_err_query', 'No se pudo consultar el endpoint de diagnósticos.');
    }
  }
};

