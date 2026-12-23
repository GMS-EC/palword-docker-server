#!/bin/bash
set -e

echo "================================================="
echo "   Iniciando Palworld Server Manager - Docker    "
echo "================================================="

# Configurar PUID y PGID si se especifican (validando formato numérico)
if [ -n "${PUID:-}" ] && [ -n "${PGID:-}" ]; then
    if ! [[ "$PUID" =~ ^[0-9]+$ ]] || ! [[ "$PGID" =~ ^[0-9]+$ ]]; then
        echo "[Palworld Server Manager] ERROR: PUID/PGID deben ser numéricos." >&2
        exit 1
    fi
    echo "[Palworld Server Manager] Configurando usuario steam con UID:${PUID} y GID:${PGID}"
    usermod -o -u "${PUID}" steam 2>/dev/null || true
    groupmod -o -g "${PGID}" steam 2>/dev/null || true
fi

PANEL_PORT="${PANEL_PORT:-8080}"
if ! [[ "$PANEL_PORT" =~ ^[0-9]{1,5}$ ]] || [ "$PANEL_PORT" -lt 1 ] || [ "$PANEL_PORT" -gt 65535 ]; then
    echo "[Palworld Server Manager] ERROR: PANEL_PORT inválido." >&2
    exit 1
fi

# Crear directorios necesarios (consolidados en el host bajo ./data/)
PAL_DIR="${PALWORLD_DATA_DIR:-/home/steam/steamcmd/palworld}"
BKP_DIR="${BACKUP_DIR:-/home/steam/palworld-backups}"
mkdir -p "$PAL_DIR" "$BKP_DIR" /app/data/.pw_state
chown -R steam:steam "$PAL_DIR" "$BKP_DIR" /app/data 2>/dev/null || true
chmod -R u+rwX,g+rwX "$PAL_DIR" "$BKP_DIR" 2>/dev/null || true
chmod 700 /app/data/.pw_state 2>/dev/null || true
chmod 600 /app/data/.pw_state/.secret_key /app/data/.pw_state/palworldmanager.db 2>/dev/null || true

# Configurar Timezone del sistema desde la variable TZ (sin path traversal)
if [ -n "${TZ:-}" ] && [[ "$TZ" =~ ^[A-Za-z0-9_/+.-]+$ ]] && [[ "$TZ" != *".."* ]] && [ -f "/usr/share/zoneinfo/${TZ}" ]; then
    echo "[Palworld Server Manager] Configurando zona horaria del contenedor: ${TZ}"
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime
    echo "${TZ}" > /etc/timezone
fi

# Generar configuración de PalWorldSettings.ini como usuario steam si existe el script
if [ -f "/home/steam/scripts/generate-config.sh" ]; then
    su -s /bin/bash steam -c 'bash /home/steam/scripts/generate-config.sh' 2>/dev/null || true
fi

# Capturar señales SIGTERM y SIGINT para apagado ordenado del contenedor
trap 'echo "[Palworld Server Manager] Capturada señal de detención..."; exit 0' SIGTERM SIGINT

export PATH="/usr/local/bin:/usr/bin:/bin:/home/steam/steamcmd:/home/steam/bin:$PATH"
export PANEL_PORT

# Arrancar el panel web de Palworld Server Manager (FastAPI + Uvicorn) como usuario steam
echo "[Palworld Server Manager] Lanzando panel web en puerto ${PANEL_PORT}..."
cd /app
exec su -s /bin/bash steam -c 'export PATH="/usr/local/bin:/usr/bin:/bin:/home/steam/steamcmd:/home/steam/bin:$PATH"; exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port "$PANEL_PORT"'
