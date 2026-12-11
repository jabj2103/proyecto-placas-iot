#!/usr/bin/env bash
# Apaga la demostracion: detiene la API (Uvicorn) y los contenedores de
# Docker Compose (Mosquitto + Node-RED). No borra evidencias ni datos.
#
# Uso:
#   ./apagar_demo.sh
#
# Para encender todo de nuevo: ./iniciar_demo.sh
set -euo pipefail

cd "$(dirname "$0")"

RUN_DIR="${TMPDIR:-/tmp}/placas-demo"
PID_FILE="$RUN_DIR/api.pid"

log() { printf '[apagar] %s\n' "$*"; }

pid_en_puerto_8000() {
    ss -ltnp 2>/dev/null | sed -n 's/.*:8000 .*pid=\([0-9][0-9]*\).*/\1/p' | head -n1
}

es_nuestra_api() {
    local pid="$1"
    [[ -n "$pid" ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q 'api_placas'
}

# --- Detener la API -----------------------------------------------------------
pid=""
if [[ -f "$PID_FILE" ]]; then
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
fi
if ! es_nuestra_api "$pid"; then
    pid="$(pid_en_puerto_8000)"
    if ! es_nuestra_api "$pid"; then
        pid=""
    fi
fi

if [[ -n "$pid" ]]; then
    log "Deteniendo la API (PID $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        kill -0 "$pid" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        log "La API no cerro con SIGTERM; enviando SIGKILL."
        kill -9 "$pid" 2>/dev/null || true
    fi
else
    log "La API no estaba en ejecucion."
fi
rm -f "$PID_FILE"

# --- Detener Docker Compose -----------------------------------------------------
if command -v docker >/dev/null 2>&1; then
    log "Deteniendo Mosquitto y Node-RED (docker compose stop)..."
    docker compose stop
else
    log "Aviso: docker no esta en el PATH; solo se detuvo la API."
fi

log "Demo apagada. Las evidencias y los datos quedan guardados en el repositorio."
