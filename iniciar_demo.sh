#!/usr/bin/env bash
# Inicializa el proyecto para la demostracion en vivo (Linux, hotspot del telefono).
#
# Que hace:
#   1. Detecta la IP del PC en el hotspot y la de Tailscale (si existe).
#   2. Localiza la ESP32-CAM en la misma red (IP indicada, ultima conocida
#      10.145.125.154 o barrido de la subred /24 buscando /status) y espera
#      hasta que responda.
#   3. Levanta Mosquitto y Node-RED con Docker Compose y espera el panel.
#   4. Arranca la API (FastPlateOCR, camara automatica, audio del servidor en
#      el PC) o reutiliza la que ya este sana en el puerto 8000.
#   5. Activa la captura automatica y el audio del servidor, y muestra las
#      URL del panel.
#
# Uso:
#   ./iniciar_demo.sh [--camara-ip IP] [--pc-ip IP] [--reiniciar-api]
#                     [--espera-camara SEGUNDOS]
#
# Para apagar todo: ./apagar_demo.sh
set -euo pipefail

cd "$(dirname "$0")"

RUN_DIR="${TMPDIR:-/tmp}/placas-demo"
LOG_FILE="$RUN_DIR/api.log"
PID_FILE="$RUN_DIR/api.pid"
ESPERA_CAMARA=60
CAMARA_IP_ARG=""
PC_IP_ARG=""
REINICIAR_API=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --camara-ip) CAMARA_IP_ARG="${2:?Falta la IP de la camara}"; shift 2 ;;
        --pc-ip) PC_IP_ARG="${2:?Falta la IP del PC}"; shift 2 ;;
        --espera-camara) ESPERA_CAMARA="${2:?Faltan los segundos de espera}"; shift 2 ;;
        --reiniciar-api) REINICIAR_API=1; shift ;;
        -h|--help)
            sed -n '2,24p' "$0"
            exit 0
            ;;
        *) echo "Opcion no reconocida: $1 (usa --help)" >&2; exit 2 ;;
    esac
done

log() { printf '[iniciar] %s\n' "$*"; }
morir() { printf '[iniciar] ERROR: %s\n' "$*" >&2; exit 1; }

detectar_ip_pc() {
    if [[ -n "$PC_IP_ARG" ]]; then
        echo "$PC_IP_ARG"
        return
    fi
    ip route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9][0-9.]*\).*/\1/p' | head -n1
}

ip_tailscale() {
    local ip=""
    if command -v tailscale >/dev/null 2>&1; then
        ip="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
    fi
    if [[ -z "$ip" ]]; then
        ip="$(ip -4 addr show tailscale0 2>/dev/null | sed -n 's/.*inet \([0-9][0-9.]*\)\/.*/\1/p' | head -n1 || true)"
    fi
    echo "$ip"
}

camara_ok() {
    local cuerpo
    cuerpo="$(curl -fsS -m 3 "http://$1/status" 2>/dev/null)" || return 1
    grep -q '"framesize"' <<<"$cuerpo"
}

buscar_en_subnet() {
    local base="${PC_IP%.*}"
    seq 1 254 | xargs -P 40 -I{} sh -c \
        'ip="$1.{}"; b=$(curl -fsS -m 1 "http://$ip/status" 2>/dev/null) || exit 0; case "$b" in *framesize*) echo "$ip";; esac' \
        sh "$base" 2>/dev/null | head -n1
}

buscar_camara() {
    local candidatos=()
    [[ -n "$CAMARA_IP_ARG" ]] && candidatos+=("$CAMARA_IP_ARG")
    [[ -n "${PLACAS_CAMARA_IP:-}" ]] && candidatos+=("$PLACAS_CAMARA_IP")
    if [[ -n "${PLACAS_CAMARA_URL:-}" ]]; then
        local host
        host="$(printf '%s' "$PLACAS_CAMARA_URL" | sed -E 's#^[a-z]+://([^/ :]+).*#\1#')"
        [[ -n "$host" ]] && candidatos+=("$host")
    fi
    candidatos+=("10.145.125.154")
    local ip
    for ip in "${candidatos[@]}"; do
        if camara_ok "$ip"; then
            echo "$ip"
            return 0
        fi
    done
    buscar_en_subnet
}

esperar_camara() {
    local inicio=$SECONDS ip=""
    while true; do
        ip="$(buscar_camara || true)"
        if [[ -n "$ip" ]]; then
            echo "$ip"
            return 0
        fi
        if (( SECONDS - inicio >= ESPERA_CAMARA )); then
            return 1
        fi
        sleep 3
    done
}

esperar_url() {
    local url="$1" segundos="$2" etiqueta="$3" inicio=$SECONDS
    while (( SECONDS - inicio < segundos )); do
        if curl -fsS -m 3 "$url" >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    morir "No respondio $etiqueta ($url) en ${segundos} s. Revisa el registro: $LOG_FILE"
}

api_sana() {
    curl -fsS -m 3 http://127.0.0.1:8000/health >/dev/null 2>&1
}

pid_en_puerto_8000() {
    ss -ltnp 2>/dev/null | sed -n 's/.*:8000 .*pid=\([0-9][0-9]*\).*/\1/p' | head -n1
}

# --- Comprobaciones previas -------------------------------------------------
command -v docker >/dev/null 2>&1 || morir "Docker no esta instalado o no esta en el PATH."
command -v curl >/dev/null 2>&1 || morir "curl no esta instalado."
[[ -x .venv/bin/python ]] || morir "Falta .venv/bin/python. Prepara el entorno una vez: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
[[ -f resultados/bloque_controlado/placas_controlado.db ]] || morir "Falta resultados/bloque_controlado/placas_controlado.db"
[[ -d work/ocr_comparacion/modelos/fastplate ]] || morir "Falta el modelo de FastPlateOCR. Descargalo una vez con: .venv/bin/python preparar_modelos.py"

mkdir -p "$RUN_DIR" resultados/locales/evidencias

PC_IP="$(detectar_ip_pc)"
[[ -n "$PC_IP" ]] || morir "No pude detectar la IP del PC. Conecta el PC al hotspot del telefono o indica --pc-ip."
TS_IP="$(ip_tailscale)"
log "IP del PC en esta red: $PC_IP${TS_IP:+ (Tailscale: $TS_IP)}"

# --- Camara -----------------------------------------------------------------
log "Buscando la ESP32-CAM (potencia la camara y deja el hotspot encendido)..."
if ! CAMARA_IP="$(esperar_camara)"; then
    morir "La camara no respondio en ${ESPERA_CAMARA} s. Enciendela con la powerbank, confirma que esta en el mismo hotspot (pulsa RST si hace falta) y reintenta, o indica su IP con --camara-ip."
fi
log "Camara encontrada en http://$CAMARA_IP/status"

# --- Docker: Mosquitto + Node-RED -------------------------------------------
log "Iniciando Mosquitto y Node-RED (docker compose up -d)..."
docker compose up -d
esperar_url "http://127.0.0.1:1880/dashboard/placas" 60 "el panel de Node-RED"
log "Panel de Node-RED listo."

# --- API --------------------------------------------------------------------
cors="http://$PC_IP:1880,http://127.0.0.1:1880"
[[ -n "$TS_IP" ]] && cors="$cors,http://$TS_IP:1880"

if [[ "$REINICIAR_API" -eq 1 ]]; then
    pid=""
    [[ -f "$PID_FILE" ]] && pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    [[ -z "$pid" ]] && pid="$(pid_en_puerto_8000)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        log "Reiniciando la API (PID $pid)..."
        kill "$pid" 2>/dev/null || true
        sleep 2
    fi
fi

if api_sana; then
    pid="$(pid_en_puerto_8000)"
    [[ -n "$pid" ]] && printf '%s\n' "$pid" >"$PID_FILE"
    log "La API ya estaba en ejecucion y sana; se reutiliza (usa --reiniciar-api para arrancarla de nuevo)."
else
    if [[ -n "$(pid_en_puerto_8000)" ]]; then
        morir "El puerto 8000 esta ocupado pero la API no responde sana. Libera el puerto o reintenta con --reiniciar-api."
    fi
    log "Arrancando la API (registro en $LOG_FILE)..."
    : >>"$LOG_FILE"
    nohup env \
        PLACAS_DB="$PWD/resultados/bloque_controlado/placas_controlado.db" \
        EVIDENCIAS_DIR="$PWD/resultados/locales/evidencias" \
        PLACAS_FASTPLATE_DIR="$PWD/work/ocr_comparacion/modelos/fastplate" \
        PLACAS_OCR_MOTOR=fastplate \
        PLACAS_CAMARA_URL="http://$CAMARA_IP" \
        PLACAS_CAMARA_TIMEOUT_S=8 \
        PLACAS_AUTO_REARME_FOTOGRAMAS=2 \
        PLACAS_AUDIO_SERVIDOR=1 \
        PLACAS_CORS_ORIGENES="$cors" \
        .venv/bin/python -m uvicorn api_placas:app --app-dir outputs --host 0.0.0.0 --port 8000 \
        >>"$LOG_FILE" 2>&1 &
    printf '%s\n' "$!" >"$PID_FILE"
fi

esperar_url "http://127.0.0.1:8000/health" 90 "la API"
log "API sana."

# --- Automatica + audio del servidor ----------------------------------------
# Ojo: POST /modo-automatico responde 400 si la automatica ya esta activa, asi
# que primero se mira /health y solo se activa cuando estaba apagada.
salud_actual="$(curl -fsS -m 5 http://127.0.0.1:8000/health 2>/dev/null || true)"
if grep -q '"activo":true' <<<"$salud_actual"; then
    log "Captura automatica ya activa."
else
    payload_auto="$(printf '{"activar":true,"camara_url":"http://%s"}' "$CAMARA_IP")"
    curl -fsS -m 10 -X POST -H 'Content-Type: application/json' -d "$payload_auto" \
        http://127.0.0.1:8000/modo-automatico >/dev/null 2>&1 \
        || log "Aviso: no pude activar la captura automatica por API; activala con el boton del panel."
fi
curl -fsS -m 10 -X POST -H 'Content-Type: application/json' -d '{"activado":true}' \
    http://127.0.0.1:8000/audio-servidor >/dev/null 2>&1 \
    || log "Aviso: no pude activar el audio del servidor por API; revisa el boton del panel."

# --- Resumen ------------------------------------------------------------------
log "Sistema listo para la demostracion:"
printf '  Panel (hotspot):  http://%s:1880/dashboard/placas\n' "$PC_IP"
printf '  Panel (este PC):  http://127.0.0.1:1880/dashboard/placas\n'
[[ -n "$TS_IP" ]] && printf '  Panel (Tailscale): http://%s:1880/dashboard/placas\n' "$TS_IP"
printf '  API:              http://%s:8000/health\n' "$PC_IP"
printf '  Camara:           http://%s/status\n' "$CAMARA_IP"
printf '  Registro API:     %s\n' "$LOG_FILE"
log "Abre el panel, deja el volumen del PC arriba y presenta una placa. Para apagar todo: ./apagar_demo.sh"
