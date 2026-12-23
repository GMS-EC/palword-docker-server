// Palworld Secure Login Controller
const LoginApp = {
  countdownInterval: null,
  remainingSeconds: 0,
  pendingMfaToken: '',

  _t(key, fallback) {
    if (window.I18n && typeof window.I18n.t === 'function') {
      const val = window.I18n.t(key, fallback);
      if (val && val !== key) return val;
    }
    return fallback !== undefined ? fallback : key;
  },

  _b64urlToBuffer(b64url) {
    const pad = '='.repeat((4 - (b64url.length % 4)) % 4);
    const b64 = (b64url + pad).replace(/-/g, '+').replace(/_/g, '/');
    const raw = atob(b64);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    return bytes.buffer;
  },

  _bufferToB64url(buf) {
    const bytes = new Uint8Array(buf);
    let bin = '';
    for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
  },

  init() {
    const loginCard = document.getElementById('login-card');
    if (loginCard) {
      if (loginCard.dataset.lockout) {
        window.SERVER_LOCKOUT_REMAINING = parseInt(loginCard.dataset.lockout, 10) || 0;
      }
      if (loginCard.dataset.locked !== undefined) {
        window.IS_LOCKED_INIT = loginCard.dataset.locked === 'true';
      }
      if (loginCard.dataset.expired !== undefined) {
        window.SESSION_EXPIRED_INIT = loginCard.dataset.expired === 'true';
      }
    }

    if (window.SERVER_LOCKOUT_REMAINING && window.SERVER_LOCKOUT_REMAINING > 0) {
      this.startLockoutCountdown(window.SERVER_LOCKOUT_REMAINING);
    }

    // Check if arrived with expired session
    const urlParams = new URLSearchParams(window.location.search);
    const isExpired = window.SESSION_EXPIRED_INIT || urlParams.get('expired') === '1';
    const expiredEl = document.getElementById('login-expired-msg');
    if (expiredEl && isExpired) {
      expiredEl.style.display = 'flex';
    }

    const pkSection = document.getElementById('login-passkey-section');
    if (pkSection && !window.PublicKeyCredential) {
      pkSection.style.display = 'none';
    }

    // Delay focus so mobile password managers (Bitwarden, etc.) have time
    // to inject credentials before we force focus on an input field.
    setTimeout(() => {
      const userInput = document.getElementById('login-username');
      const passInput = document.getElementById('login-password');
      if (userInput && !userInput.value) {
        userInput.focus();
      } else if (passInput && !passInput.value) {
        passInput.focus();
      }
    }, 600);
  },

  async submitLogin(event) {
    if (event) event.preventDefault();

    if (this.remainingSeconds > 0) {
      return;
    }

    const userInput = document.getElementById('login-username');
    const passInput = document.getElementById('login-password');
    const submitBtn = document.getElementById('btn-login-submit');
    const btnIcon = document.getElementById('btn-login-icon');
    const btnText = document.getElementById('btn-login-text');
    const errorAlert = document.getElementById('login-error-msg');

    const username = userInput ? userInput.value.trim() : '';
    const password = passInput ? passInput.value : '';

    if (!username) {
      this.showError("Por favor ingresa el nombre de usuario.");
      if (userInput) userInput.focus();
      return;
    }

    if (!password) {
      this.showError("Por favor ingresa la contraseña de administrador.");
      if (passInput) passInput.focus();
      return;
    }

    // Set UI loading state
    if (submitBtn) submitBtn.disabled = true;
    if (btnIcon) btnIcon.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="spin-icon"><line x1="12" y1="2" x2="12" y2="6"/><line x1="12" y1="18" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"/><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="6" y2="12"/><line x1="18" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"/><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"/></svg>';
    if (btnText) btnText.textContent = 'Verificando...';
    if (errorAlert) errorAlert.style.display = 'none';

    try {
      const res = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password })
      });

      const data = await res.json().catch(() => ({}));

      if (res.status === 200 && (data.status === 'mfa_required' || data.mfa_required) && data.mfa_token) {
        this.pendingMfaToken = data.mfa_token;
        const loginForm = document.getElementById('login-form');
        const mfaForm = document.getElementById('login-2fa-form');
        const codeInput = document.getElementById('login-2fa-code');
        if (loginForm) loginForm.style.display = 'none';
        if (mfaForm) mfaForm.style.display = 'block';
        if (codeInput) {
          codeInput.value = '';
          codeInput.focus();
        }
        return;
      }

      if (res.status === 200 && data.status === 'success') {
        if (btnIcon) btnIcon.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';
        if (btnText) btnText.textContent = 'Acceso concedido';
        if (submitBtn) submitBtn.style.backgroundColor = '#238636';

        // Redirect to authenticated dashboard
        setTimeout(() => {
          window.location.href = '/';
        }, 300);
        return;
      }

      if (res.status === 429) {
        // Rate limited / Locked out
        const retryAfter = parseInt(res.headers.get('Retry-After') || '600', 10);
        this.startLockoutCountdown(retryAfter);
        return;
      }

      // 401 or other error
      const detail = data.detail || 'Usuario o contraseña incorrectos.';
      this.showError(detail);
      this.shakeCard();
      if (passInput) {
        passInput.value = '';
        passInput.focus();
      }

    } catch (err) {
      this.showError("Error de conexión con el servidor: " + err.message);
    } finally {
      if (this.remainingSeconds <= 0 && submitBtn) {
        submitBtn.disabled = false;
        if (btnIcon) btnIcon.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><polyline points="10 17 15 12 10 7"/><line x1="15" y1="12" x2="3" y2="12"/></svg>';
        if (btnText) btnText.textContent = 'Iniciar Sesión';
      }
    }
  },

  cancel2FA() {
    this.pendingMfaToken = '';
    const loginForm = document.getElementById('login-form');
    const mfaForm = document.getElementById('login-2fa-form');
    const errorAlert = document.getElementById('login-error-msg');
    if (mfaForm) mfaForm.style.display = 'none';
    if (loginForm) loginForm.style.display = 'block';
    if (errorAlert) errorAlert.style.display = 'none';
  },

  async submit2FA(event) {
    if (event) event.preventDefault();
    const codeInput = document.getElementById('login-2fa-code');
    const btn = document.getElementById('btn-login-2fa-submit');
    const btnText = document.getElementById('btn-login-2fa-text');
    const errorAlert = document.getElementById('login-error-msg');
    const code = codeInput ? codeInput.value.trim() : '';

    if (!code || !this.pendingMfaToken) {
      this.showError(this._t('login_2fa_required', 'Ingresa tu código 2FA.'));
      return;
    }

    if (btn) btn.disabled = true;
    if (btnText) btnText.textContent = this._t('login_verifying', 'Verificando...');
    if (errorAlert) errorAlert.style.display = 'none';

    try {
      const res = await fetch('/api/auth/login/2fa', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mfa_token: this.pendingMfaToken, code })
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.status === 'success') {
        if (btnText) btnText.textContent = 'Acceso concedido';
        setTimeout(() => { window.location.href = '/'; }, 250);
        return;
      }
      this.showError(data.detail || this._t('login_2fa_invalid', 'Código 2FA inválido.'));
      this.shakeCard();
      if (codeInput) {
        codeInput.value = '';
        codeInput.focus();
      }
    } catch (err) {
      this.showError('Error de conexión con el servidor: ' + err.message);
    } finally {
      if (btn) btn.disabled = false;
      if (btnText) btnText.textContent = this._t('login_2fa_submit', 'Verificar 2FA');
    }
  },

  async loginWithPasskey() {
    if (this.remainingSeconds > 0) return;
    if (!window.PublicKeyCredential || !navigator.credentials || typeof navigator.credentials.get !== 'function') {
      this.showError(this._t('login_passkey_unsupported', 'Tu navegador o conexión actual (requiere HTTPS/localhost) no soporta Passkeys.'));
      return;
    }

    const userInput = document.getElementById('login-username');
    const pkBtn = document.getElementById('btn-passkey-login');
    const pkText = document.getElementById('btn-passkey-text');
    const errorAlert = document.getElementById('login-error-msg');
    const username = userInput ? userInput.value.trim() : '';

    if (pkBtn) pkBtn.disabled = true;
    if (pkText) pkText.textContent = this._t('login_passkey_waiting', 'Esperando Passkey...');
    if (errorAlert) errorAlert.style.display = 'none';

    try {
      const optRes = await fetch('/api/auth/passkeys/login/options', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username || null })
      });
      const optData = await optRes.json().catch(() => ({}));
      if (!optRes.ok || !optData.options) {
        this.showError(optData.detail || this._t('login_passkey_error', 'No se pudo iniciar la autenticación con Passkey.'));
        return;
      }

      const publicKey = Object.assign({}, optData.options);
      publicKey.challenge = this._b64urlToBuffer(publicKey.challenge);
      if (Array.isArray(publicKey.allowCredentials)) {
        publicKey.allowCredentials = publicKey.allowCredentials.map((cred) => Object.assign({}, cred, {
          id: this._b64urlToBuffer(cred.id)
        }));
      }

      const assertion = await navigator.credentials.get({ publicKey });
      if (!assertion || !assertion.response) {
        this.showError(this._t('login_passkey_cancelled', 'Autenticación con Passkey cancelada.'));
        return;
      }

      const credentialPayload = {
        id: assertion.id,
        rawId: this._bufferToB64url(assertion.rawId),
        type: assertion.type,
        response: {
          authenticatorData: this._bufferToB64url(assertion.response.authenticatorData),
          clientDataJSON: this._bufferToB64url(assertion.response.clientDataJSON),
          signature: this._bufferToB64url(assertion.response.signature),
          userHandle: assertion.response.userHandle ? this._bufferToB64url(assertion.response.userHandle) : null
        }
      };

      const verRes = await fetch('/api/auth/passkeys/login/verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          challenge_id: optData.challenge_id,
          credential: credentialPayload
        })
      });
      const verData = await verRes.json().catch(() => ({}));
      if (verRes.ok && verData.status === 'success') {
        if (pkText) pkText.textContent = 'Acceso concedido';
        setTimeout(() => { window.location.href = '/'; }, 250);
        return;
      }
      this.showError(verData.detail || this._t('login_passkey_error', 'No se pudo verificar la Passkey.'));
      this.shakeCard();
    } catch (err) {
      if (err && err.name === 'NotAllowedError') {
        this.showError(this._t('login_passkey_cancelled', 'Autenticación con Passkey cancelada o expirada.'));
      } else {
        this.showError(this._t('login_passkey_error', 'Error con Passkey: ') + (err.message || err));
      }
    } finally {
      if (pkBtn) pkBtn.disabled = false;
      if (pkText) pkText.textContent = this._t('login_passkey_btn', 'Iniciar con Passkey');
    }
  },

  startLockoutCountdown(seconds) {
    if (this.countdownInterval) {
      clearInterval(this.countdownInterval);
      this.countdownInterval = null;
    }

    this.remainingSeconds = seconds;
    const userInput = document.getElementById('login-username');
    const passInput = document.getElementById('login-password');
    const submitBtn = document.getElementById('btn-login-submit');
    const btnIcon = document.getElementById('btn-login-icon');
    const btnText = document.getElementById('btn-login-text');
    const errorAlert = document.getElementById('login-error-msg');

    if (userInput) userInput.disabled = true;
    if (passInput) passInput.disabled = true;
    if (submitBtn) {
      submitBtn.disabled = true;
      if (btnIcon) btnIcon.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>';
      if (btnText) btnText.textContent = 'Bloqueado';
    }

    const updateUI = () => {
      if (this.remainingSeconds <= 0) {
        clearInterval(this.countdownInterval);
        this.countdownInterval = null;
        this.remainingSeconds = 0;

        if (userInput) userInput.disabled = false;
        if (passInput) passInput.disabled = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          if (btnIcon) btnIcon.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><polyline points="10 17 15 12 10 7"/><line x1="15" y1="12" x2="3" y2="12"/></svg>';
          if (btnText) btnText.textContent = 'Iniciar Sesión';
        }

        if (errorAlert) {
          errorAlert.style.display = 'block';
          errorAlert.style.backgroundColor = 'rgba(56, 139, 253, 0.1)';
          errorAlert.style.borderColor = '#388bfd';
          errorAlert.style.color = '#79c0ff';
          errorAlert.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#58a6ff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:text-bottom; margin-right:4px;"><polyline points="20 6 9 17 4 12"/></svg> El periodo de bloqueo ha finalizado. Ya puedes intentar acceder nuevamente.';
        }
        return;
      }

      const m = Math.floor(this.remainingSeconds / 60);
      const s = this.remainingSeconds % 60;
      const fmt = `${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`;

      if (errorAlert) {
        errorAlert.style.display = 'block';
        errorAlert.style.backgroundColor = 'rgba(248, 81, 73, 0.12)';
        errorAlert.style.borderColor = '#f85149';
        errorAlert.style.color = '#ff7b72';
        errorAlert.innerHTML = `
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#f85149" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:text-bottom; margin-right:4px;"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
          <strong>Acceso bloqueado por seguridad</strong> debido a demasiados intentos fallidos.<br>
          Podrás intentar de nuevo en: <span style="font-weight: 700; font-family: var(--font-mono); color: #f85149;">${fmt}</span>
        `;
      }

      this.remainingSeconds--;
    };

    updateUI();
    this.countdownInterval = setInterval(updateUI, 1000);
  },

  togglePasswordVisibility() {
    const passInput = document.getElementById('login-password');
    const toggleBtn = document.getElementById('login-password-toggle');
    if (!passInput) return;

    if (passInput.type === 'password') {
      passInput.type = 'text';
      if (toggleBtn) toggleBtn.innerHTML = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';
    } else {
      passInput.type = 'password';
      if (toggleBtn) toggleBtn.innerHTML = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
    }
  },

  showError(message) {
    const errorAlert = document.getElementById('login-error-msg');
    if (errorAlert) {
      errorAlert.style.display = 'block';
      errorAlert.style.backgroundColor = 'rgba(248, 81, 73, 0.12)';
      errorAlert.style.borderColor = '#f85149';
      errorAlert.style.color = '#f85149';
      errorAlert.innerHTML = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#f85149" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:text-bottom; margin-right:4px;"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg> ${this.escapeHtml(message)}`;
    }
  },

  shakeCard() {
    const card = document.getElementById('login-card');
    if (card) {
      card.classList.remove('shake-anim');
      // Trigger reflow
      void card.offsetWidth;
      card.classList.add('shake-anim');
    }
  },

  escapeHtml(str) {
    if (!str) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }
};

document.addEventListener('DOMContentLoaded', () => {
  LoginApp.init();
});
