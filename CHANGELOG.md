# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.1] - 2026-12-23

### Security
- **Autenticación y sesiones**: verificación 2FA/TOTP obligatoria en `POST /login` (`403` si la cuenta tiene TOTP activo), bloqueo total de lectura/sobrescritura de `secret_key` en `/api/settings` y `/api/config`, expiración `expires_at` + persistencia en `revoked_tokens` en `user_sessions`, revocación de token anterior en `/api/auth/refresh`, extracción de `Bearer` en logout, rate-limit en `/api/auth/passkeys/login/{options,verify}`, y soporte seguro de `TRUST_PROXY_HEADERS`, `TRUSTED_PROXY_HOPS`, `WEBAUTHN_RP_ID` y `WEBAUTHN_ORIGIN`.
- **RBAC y aislamiento real entre instancias**: protección contra modificación/cambio de contraseña de cuentas `owner` por no-owners, validación de `instance_id` en la URL para `PUT/DELETE /api/instances/{id}`, rechazo estricto (`400`/`404`) ante `X-Pw-Instance`/`pw_instance` inválido o inexistente sin fallback a la raíz global, aislamiento por instancia en `backups/`, `scope="custom"`, WebSockets `/ws/*`, `/api/diagnostics/system`, `GET /api/system/monitor` y `PalSettingsManager`, y exigencia de permisos en `POST /api/activity/clear`, `start-all`/`stop-all` y `POST /api/tasks/run`.
- **Archivos, respaldos, SSRF e inyección**: enmascarado de secretos en `/api/webhooks/config` (`has_*` y preservación en auto-guardado/prueba en UI), validación estricta contra SSRF/CRLF en Discord Webhook, SMTP y Telegram (con escape HTML), validación estricta de `PalWorldSettings.ini` (claves, saltos de línea, paréntesis, allowlist y RAW *case-insensitive*) y de direcciones Playit.gg, extracción streaming segura para ZIP/TAR con bloqueo de symlinks/dispositivos/ZipBomb/TarBomb, staging atómico con rollback en restauración de respaldos, aplicación estricta de `DISK_QUOTA_GB` y límite `413` en subida por fragmentos.
- **Subprocesos, Docker y CI/CD**: sanitización de comandos e identificadores en `PalRconClient`, seguimiento y cancelación limpia de SteamCMD (`start_new_session=True`, `cancel_install()` en `lifespan`, `SKIP_STEAMCMD_UPDATE=1`), `stop_server()` no bloqueante con presupuesto dentro de `stop_grace_period: 30s`, validación de `PUID`/`PGID`/`PANEL_PORT`/`TZ` y permisos `0700`/`0600` en `scripts/init.sh`, `--max-time 5` sin falso positivo en `scripts/healthcheck.sh`, y endurecimiento de `.github/workflows/release.yml` (variables vía `env:` y tags Docker alineados a `tag_created == 'true'`).
- **Frontend y XSS**: escape JSON (`\u003c`/`\u003e`/`\u0026`) en `index.html`, escape HTML en cola de subida (`files.js`) y tabla de tareas con delegación de eventos (`tasks.js`), manejo correcto de `403` en `console.js` y `app.js`, y CSP endurecida (`object-src 'none'`, `form-action 'self'`).

### Added
- **Iconos PNG para PWA (iOS/Android)**: generados `apple-touch-icon.png` (`180×180`), `icon-192.png` (`192×192`) e `icon-512.png` (`512×512`) desde `web/static/img/logo.svg`, integrados en `base.html`, `manifest.json` y `sw.js`.

### Fixed
- **2FA, Passkeys y sesiones en cuenta/usuarios**:
  - Añadido endpoint `POST /api/auth/sessions/clear-revoked` (corrige error `405 Method Not Allowed` al pulsar *Limpiar cerradas*) y devuelto `revoked_count` en `POST /api/auth/sessions/revoke-others`.
  - Corregido el renderizado del QR en `POST /api/auth/2fa/setup` (`qr_data_uri` + `qr_svg`) y flexibilizada la desactivación en `POST /api/auth/2fa/disable` (acepta contraseña, TOTP con `window=2`, códigos de recuperación o desactivación directa para `owner`/`admin` con confirmación).
  - Añadidos controles administrativos de seguridad en el modal **Editar Usuario** (`POST /api/users/{id}/2fa/disable` y `DELETE /api/users/{id}/passkeys`, protegidos por `_guard_owner_target`).

### Changed
- **Documentación y Compose**: actualizados `README.md` (ES/EN) para reflejar la arquitectura multi-instancia con Hub centralizado y `docker-compose.yml` para documentar `TRUST_PROXY_HEADERS`, `UPDATE_ON_START` y dejar `NET_METRICS_MODE` / `NET_INTERFACE` comentadas por defecto.

### Removed
- Eliminada plantilla huérfana `web/templates/tabs/mods.html`, archivo muerto `web/static/js/installer.js` y referencias residuales en `.dockerignore` / `.gitignore`.

## [2.0.0] - 2026-12-22

### Added
- **Dual Hub / Server Workspace**:
  - New Hub landing view showing configured Palworld servers, global KPIs, quick actions (`Actualizar`, `Respaldar BD`, `Actualizar SteamCMD`, `Iniciar Todo`, `Detener Todo`, `+ Nuevo Servidor`), and empty-state onboarding with `0` auto-seeded instances.
  - Dynamic sidebar mode switching between Hub (`Servidores`, `Monitor`, `Notificaciones`, `Usuarios`) and per-server management (`Consola`, `Métricas`, `Jugadores`, `Tareas`, `Respaldos`, `Registros`, `Webhooks`, `Archivos`, `Ajustes`).
- **SQLite WAL Persistence & `enc1$` Encryption**:
  - Migrated runtime state, instances, tasks, activity logs, players, webhooks, RBAC, MFA, passkeys, and notification logs to SQLite WAL (`data/.pw_state/palworldmanager.db`) with HMAC-SHA256-CTR Encrypt-then-MAC (`enc1$`).
- **RBAC, 2FA (TOTP) & Passkeys**:
  - Fine-grained roles and permissions (`console`, `power`, `players`, `files`, `backups`, `tasks`, `mods`, `settings`, `logs`, `instances`, `users.manage`, `roles.manage`, `system.backup`), session management, anti-lockout protection, and account security modal.
- **Global Network & Performance Monitor**:
  - Isolated app traffic accounting (`app_http`), container/host NIC detection excluding loopback, and disk usage deduplication across overlapping mounts.
- **Global Admin Notifications (`Notificaciones`)**:
  - Centralized SMTP email and Telegram bot configuration with delivery log table inside the Hub.
- **Vector Branding (`logo.svg`) & Palworld Login Palette**:
  - Replaced legacy PNG logo with `logo.svg` and updated the login card top accent stripe to Palworld colors (`#FFD000`, `#5BC8F7`, `#2A4385`).

### Changed
- **Consolidated Host Volumes under `./data/`**:
  - Default Docker Compose layout now keeps state (`./data:/app/data`), server binaries/worlds (`./data/server:/home/steam/steamcmd/palworld`), and backups (`${BACKUPS_PATH:-./data/backups}:/home/steam/palworld-backups`) under a single `./data/` directory, with optional `BACKUPS_PATH` override commented in `.env.example`.
- **Simplified Playit.gg Configuration**:
  - Added public `IP:port` / domain configuration directly to Create and Edit server modals, synced across Hub cards, server sidebar, `Ajustes`, and Discord previews. Removed unnecessary separate Steam Query IP field.
- **Redesigned `Respaldos` Tab**:
  - Streamlined `.tar.gz` backup list with download/restore/delete actions, banner linking to `Tareas`, and a 6-field automatic backup policy panel synchronized with `tasks_config` (`Broadcast` RCON pre/post hooks).
- **Per-Server `Webhooks` UX**:
  - Focused strictly on Discord Webhooks with toggle switches for all events, auto-save on change with rollback on API errors, and a compact save icon button beside the Webhook URL input (Enter key supported).
- **On-Demand SteamCMD Auto-Install & Pre-Install Settings**:
  - Starting an instance without `PalServer.sh` automatically launches SteamCMD (`2394010`) in the background, streams live progress to `Consola` in `INSTALLING` state (preventing concurrent installs), and auto-starts the server upon completion.
  - Users with `settings` permission can configure and save `PalWorldSettings.ini` before the binary is installed, while ports, max players, Playit.gg, and resource limits remain locked to `owner`/`admin` (`403`).
  - Removed the per-server `Instalador` tab and legacy `'Setup'` prompts; SteamCMD (`2394010`) manual update/validation stays available to admins in the Hub.

### Fixed
- **Diagnostics Endpoint & Language Event Sync**:
  - Added `/api/diagnostics/analyze` alias for console diagnostics modal and normalized all frontend listeners to `pw:language_changed`.
- **File Explorer Hardening**:
  - Added binary file detection (rejects NUL-byte files with HTTP `400`), per-instance root isolation for secondary instances, and expanded backup download/delete route aliases.
- **Empty Clean Startup & Default Ports**:
  - Removed auto-seeding of `"Principal"` (`main`) on clean installs and restored default first-server ports (`8211`, `27015`, `25575`, `8212`).

## [1.0.0] - 2026-10-17

### Added
- **Palworld Dedicated Server Engine**:
  - Full native 64-bit Linux server support managed directly via official SteamCMD.
  - Automated initial download, installation, and file verification.
  - Multi-threaded performance flags (`-useperfthreads`, `-NoAsyncLoadingThread`, `-UseMultithreadForDS`).
  - Support for public community listing (`-publiclobby`).

- **Interactive Web Management Panel**:
  - Modern dark-themed dashboard built with pure CSS and Vanilla JavaScript.
  - Interactive server lifecycle controls: Start, Graceful Stop (with pre-shutdown save), Force Kill, Restart, and Instant Save (`SaveWorld`).
  - In-game global broadcast announcements (`Broadcast`) directly from the top bar.
  - Real-time terminal with live WebSocket log streaming and interactive command input.

- **Intelligent Diagnostics & Health Monitoring**:
  - Automatic error and crash detector analyzing server logs and process state.
  - Live system telemetry: host CPU usage, container RAM with Cgroups v1/v2 compatibility, disk usage, uptime, and server FPS.
  - High-performance canvas chart for real-time CPU, RAM, and tickrate monitoring.

- **Player & Tamer Management**:
  - Real-time player listing powered by REST API (`/v1/api/players`) and RCON (`ShowPlayers`).
  - Details per player: Name, Player UID, Steam ID, Ping, Level, and IP Address.
  - Player moderation: Kick, Ban (with custom reason modal), and Unban.
  - Persistent connection history and audit logs.

- **PalWorldSettings.ini Configuration Suite**:
  - Visual settings editor organized into logical categories (General, Experience & Spawns, Combat Multipliers, Survival & Hunger, World Rules, Network & Security).
  - Raw INI editor with syntax highlighting, live validation, and search filter.
  - Safe persistence to `Pal/Saved/Config/LinuxServer/PalWorldSettings.ini` without requiring container recreation.

- **Selective Backup Engine**:
  - Full and custom scope backups compressed into `.tar.gz` archives.
  - Automated pre-restore safety snapshots and 1-click restore.
  - Direct backup download and automatic retention pruning (`BACKUP_MAX_COUNT`).

- **Automation & Task Scheduler**:
  - Automated periodic backups, scheduled restarts with chat warnings, recurring `SaveWorld`, and version checks.
  - Cron expression scheduler and interval timer support.

- **Multi-Channel Webhook Notifications**:
  - Rich Discord embed notifications for server state changes, backups, and player joins/leaves.
  - Telegram Bot alerts and SMTP Email notifications with clean templates.
  - Integrated notification test buttons per channel.

- **Secure Web File Manager**:
  - Directory browser restricted to container paths with path-traversal protection.
  - Inline text editor for `.ini`, `.json`, `.txt`, and `.sh` files with Ctrl+S shortcut.
  - File upload, download, rename, duplicate, zip, and unzip capabilities.

- **Security & Multi-Language**:
  - Session-based authentication with bcrypt password hashing and brute-force rate limiting.
  - Full bilingual localization (English / Spanish) with dynamic runtime switching.
