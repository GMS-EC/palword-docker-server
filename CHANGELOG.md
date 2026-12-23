# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
