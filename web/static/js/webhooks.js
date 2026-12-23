// Palworld Webhooks Management Script (Discord-only por servidor, auto-guardado y botón-icono URL)
const Webhooks = {
  config: null,
  _bound: false,
  _savedUrl: '',
  _hasSavedUrl: false,
  _savedLang: 'es',

  init() {
    if (this._initialized) return;
    this._initialized = true;
    this.bindEvents();
    window.addEventListener('pw:language_changed', () => {
      if (window.I18n && typeof window.I18n.apply === 'function') {
        const pane = document.getElementById('tab-webhooks');
        if (pane) window.I18n.apply(pane);
      }
    });
  },

  _t(key, fallback) {
    if (typeof I18n !== 'undefined' && typeof I18n.t === 'function') {
      const val = I18n.t(key, fallback);
      if (val && val !== key) return val;
    }
    return fallback !== undefined ? fallback : key;
  },

  _notify(msg, type) {
    if (window.App && typeof App.showToast === 'function') {
      App.showToast(msg, type || 'info');
    }
  },

  _setUrlStatus(text, color) {
    const el = document.getElementById('webhook-url-status');
    if (!el) return;
    el.textContent = text || '';
    el.style.color = color || 'var(--text-dim)';
  },

  bindEvents() {
    if (this._bound) return;
    this._bound = true;

    const urlInput = document.getElementById('webhook-discord-url');
    if (urlInput) {
      urlInput.addEventListener('input', () => {
        const cur = urlInput.value.trim();
        if (cur !== this._savedUrl) {
          this._setUrlStatus(this._t('webhooks.unsaved_url', 'Cambios sin guardar'), '#e3b341');
        } else {
          this._setUrlStatus('', 'var(--text-dim)');
        }
      });
      urlInput.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          this.saveUrlOnly();
        }
      });
    }

    const enableEl = document.getElementById('webhook-discord-enable');
    if (enableEl) {
      enableEl.addEventListener('change', () => {
        const nextVal = Boolean(enableEl.checked);
        const prevVal = !nextVal;
        this._autoSavePatch({ discord: { enabled: nextVal } }, () => {
          enableEl.checked = prevVal;
        });
      });
    }

    const langEl = document.getElementById('webhook-lang');
    if (langEl) {
      langEl.addEventListener('change', () => {
        const nextLang = String(langEl.value || 'es');
        const prevLang = this._savedLang || 'es';
        this._autoSavePatch({ language: nextLang }, () => {
          langEl.value = prevLang;
        }).then((ok) => {
          if (ok) this._savedLang = nextLang;
        });
      });
    }

    document.querySelectorAll('#tab-webhooks input[data-wh-event]').forEach((cb) => {
      cb.addEventListener('change', () => {
        const evKey = cb.getAttribute('data-wh-event');
        if (!evKey) return;
        const nextVal = Boolean(cb.checked);
        const prevVal = !nextVal;
        this._autoSavePatch({ events: { [evKey]: nextVal } }, () => {
          cb.checked = prevVal;
        });
      });
    });
  },

  async loadConfig() {
    this.bindEvents();
    try {
      const res = await fetch('/api/webhooks/config', { cache: 'no-store', credentials: 'same-origin' });
      if (!res.ok) throw new Error(this._t('t_webhook_err_load', 'Error al obtener configuración de webhooks'));
      this.config = await res.json();
      this.populateUI(this.config);
    } catch (err) {
      console.error('[Webhooks]', err);
      this._notify(err.message, 'danger');
    }
  },

  syncInstanceConnectionPreview(inst) {
    const previewEl = document.getElementById('webhook-conn-preview');
    if (!previewEl) return;
    const active = inst || (window.PwHub && typeof window.PwHub.getActiveInstance === 'function' ? window.PwHub.getActiveInstance() : null);
    const pub = (active && active.public_address ? String(active.public_address).trim() : '');
    const port = (active && active.server_port) || 8211;
    if (pub) {
      previewEl.textContent = pub + ' (Playit.gg / Público)';
      previewEl.style.color = 'var(--accent-info)';
    } else if (this.config && this.config.server_info && this.config.server_info.is_custom) {
      previewEl.textContent = this.config.server_info.address + ' (Playit.gg / Público)';
      previewEl.style.color = 'var(--accent-info)';
    } else {
      previewEl.textContent = port + ' UDP (Local / Predeterminado)';
      previewEl.style.color = 'var(--text-muted)';
    }
  },

  populateUI(cfg) {
    if (!cfg) return;

    const discord = cfg.discord || {};
    const dEn = document.getElementById('webhook-discord-enable');
    const dUrl = document.getElementById('webhook-discord-url');
    const langEl = document.getElementById('webhook-lang');
    if (dEn) dEn.checked = !!discord.enabled;
    const urlVal = String(discord.webhook_url || '').trim();
    if (dUrl) dUrl.value = urlVal;
    this._savedUrl = urlVal;
    this._hasSavedUrl = Boolean(discord.has_webhook_url || urlVal);
    if (this._hasSavedUrl && !urlVal) {
      this._setUrlStatus(this._t('webhooks.url_saved_badge', 'Guardado'), '#3fb950');
    } else {
      this._setUrlStatus('', 'var(--text-dim)');
    }

    const langVal = cfg.language ? String(cfg.language) : 'es';
    if (langEl) langEl.value = langVal;
    this._savedLang = langVal;

    const ev = cfg.events || {};
    const setEv = (id, key, defVal) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.checked = ev[key] !== undefined ? Boolean(ev[key]) : defVal;
    };
    setEv('webhook-event-start', 'server_start', true);
    setEv('webhook-event-stop', 'server_stop', true);
    setEv('webhook-event-crash', 'server_crash', true);
    setEv('webhook-event-backup', 'backup_created', true);
    setEv('webhook-event-task', 'task_executed', true);
    setEv('webhook-event-player', 'player_join', false);
    setEv('webhook-event-player-leave', 'player_leave', false);

    this.syncInstanceConnectionPreview();
  },

  collectPayload() {
    const url = (document.getElementById('webhook-discord-url')?.value || '').trim();
    const enabledEl = document.getElementById('webhook-discord-enable');
    const enabled = enabledEl ? Boolean(enabledEl.checked) : Boolean(url);
    const language = (document.getElementById('webhook-lang')?.value || 'es').trim();

    return {
      language,
      discord: {
        enabled,
        webhook_url: url
      },
      events: {
        server_start: Boolean(document.getElementById('webhook-event-start')?.checked),
        server_stop: Boolean(document.getElementById('webhook-event-stop')?.checked),
        server_crash: Boolean(document.getElementById('webhook-event-crash')?.checked),
        backup_created: Boolean(document.getElementById('webhook-event-backup')?.checked),
        task_executed: Boolean(document.getElementById('webhook-event-task')?.checked),
        player_join: Boolean(document.getElementById('webhook-event-player')?.checked),
        player_leave: Boolean(document.getElementById('webhook-event-player-leave')?.checked)
      }
    };
  },

  async _autoSavePatch(patch, onRollback) {
    try {
      const res = await fetch('/api/webhooks/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify(patch)
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (typeof onRollback === 'function') onRollback();
        this._notify(data.detail || this._t('webhooks.autosave_error', 'No se pudo guardar el cambio.'), 'danger');
        return false;
      }
      if (data.config) this.config = data.config;
      this._notify(this._t('webhooks.autosaved', 'Cambio guardado automáticamente.'), 'success');
      return true;
    } catch (_) {
      if (typeof onRollback === 'function') onRollback();
      this._notify(this._t('webhooks.autosave_error', 'Error de red al guardar el cambio.'), 'danger');
      return false;
    }
  },

  async saveUrlOnly() {
    const urlInput = document.getElementById('webhook-discord-url');
    const btn = document.getElementById('btn-save-webhook-url');
    const url = (urlInput ? urlInput.value : '').trim();
    if (btn) btn.disabled = true;
    try {
      const res = await fetch('/api/webhooks/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ discord: { webhook_url: url } })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        this._setUrlStatus(this._t('webhooks.autosave_error', 'Error al guardar'), '#f85149');
        this._notify(data.detail || this._t('t_webhook_err_save', 'Error al guardar URL del webhook.'), 'danger');
        return false;
      }
      this.config = data.config || this.config;
      this._savedUrl = url;
      this._hasSavedUrl = Boolean((data.config && data.config.discord && data.config.discord.has_webhook_url) || url || this._hasSavedUrl);
      this._setUrlStatus(this._t('webhooks.url_saved_badge', 'Guardado'), '#3fb950');
      this._notify(this._t('t_webhook_saved_success', 'URL de Discord Webhook guardada.'), 'success');
      return true;
    } catch (_) {
      this._setUrlStatus(this._t('webhooks.autosave_error', 'Error de conexión'), '#f85149');
      this._notify(this._t('t_webhook_err_save', 'Error de conexión al guardar URL del webhook.'), 'danger');
      return false;
    } finally {
      if (btn) btn.disabled = false;
    }
  },

  async saveConfig() {
    const payload = this.collectPayload();
    try {
      const res = await fetch('/api/webhooks/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || this._t('t_webhook_err_save', 'Error al guardar configuración de webhooks'));
      this.config = data.config || payload;
      this._savedUrl = payload.discord.webhook_url;
      this._hasSavedUrl = Boolean((data.config && data.config.discord && data.config.discord.has_webhook_url) || payload.discord.webhook_url || this._hasSavedUrl);
      this._savedLang = payload.language;
      this._setUrlStatus(this._t('webhooks.url_saved_badge', 'Guardado'), '#3fb950');
      this.syncInstanceConnectionPreview();
      return true;
    } catch (err) {
      this._notify(err.message, 'danger');
      return false;
    }
  },

  async testDiscord() {
    const url = (document.getElementById('webhook-discord-url')?.value || '').trim();
    if (!url && !this._hasSavedUrl) {
      this._notify(this._t('webhooks.url_required', 'Por favor ingresa primero la URL del Webhook de Discord.'), 'warning');
      return;
    }

    const btn = document.getElementById('btn-test-discord');
    const origHtml = btn ? btn.innerHTML : '';
    if (btn) btn.disabled = true;

    try {
      if (url && url !== this._savedUrl) {
        const ok = await this.saveUrlOnly();
        if (!ok) return;
      }
      this._notify(this._t('webhooks.testing', 'Enviando notificación de prueba a Discord...'), 'info');
      const res = await fetch('/api/webhooks/test/discord', {
        method: 'POST',
        credentials: 'same-origin'
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || this._t('webhooks.test_failed', 'No se pudo entregar la notificación a Discord.'));
      this._notify(data.message || this._t('t_webhook_test_success', 'Notificación de prueba enviada con éxito.'), 'success');
    } catch (err) {
      console.error('[Webhooks Test Discord]', err);
      this._notify(err.message, 'danger');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = origHtml;
      }
    }
  }
};

window.Webhooks = Webhooks;
window.PwWebhooks = Webhooks;

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => Webhooks.init());
} else {
  Webhooks.init();
}
