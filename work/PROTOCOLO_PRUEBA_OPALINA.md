# Protocolo de prueba simulada con placas de papel opalina

Objetivo: medir por etapas por qué un vehículo que no se detiene no alcanza a ser leído, usando **placas sintéticas impresas en papel mate** (sin reflejos) en lugar de vehículos reales. No se usan placas ni basesde datos institucionales.

## 1. Preparar la cámara

1. Edita `outputs/CameraWebServerPlacas/config_local.h`: rellena `PLACAS_WIFI_SSID` y `PLACAS_WIFI_PASSWORD`. La URL de la API ya apunta a `192.168.1.23:8000`. El archivo está ignorado por Git.
2. Arduino IDE V2: placa **AI Thinker ESP32-CAM**, paquete ESP32 de Espressif 3.3.10. Abre `CameraWebServerPlacas.ino` y grábalo.
3. Monitor serie a 115200: copia la IP que imprime la cámara. Debe estar en la misma red que el portátil.

## 2. Arrancar servicios y API

```bash
cd /home/haider/Documentos/IoT/proyecto-placas-iot
docker compose up -d          # Mosquitto en 18884 y Node-RED en 1880

export PLACAS_DB="$PWD/resultados/bloque_controlado/placas_controlado.db"
export EVIDENCIAS_DIR="$PWD/resultados/locales/evidencias_opalina"
export PLACAS_FASTPLATE_DIR="$PWD/work/ocr_comparacion/modelos/fastplate"
export PLACAS_OCR_MOTOR=fastplate
export PLACAS_CAMARA_URL='http://IP_DE_LA_CAMARA'   # sin barra final
export PLACAS_AUTO_METRICAS=1
export PLACAS_AUTO_INTERVALO_S=0.5
export PLACAS_CAMARA_TIMEOUT_S=10   # la ESP32-CAM puede tardar varios segundos por JPEG
.venv/bin/python -m uvicorn api_placas:app --app-dir outputs --host 192.168.1.23 --port 8000
```

Verifica la cámara desde otra terminal:

```bash
curl -s -D - -o /tmp/opencode/camara.jpg http://IP_DE_LA_CAMARA/capture | head -5
```

Debe devolver `200`, `Content-Type: image/jpeg` y el header `X-Timestamp`. En el navegador abre `http://192.168.1.23:1880/dashboard/placas` (instala `@flowfuse/node-red-dashboard` e importa `outputs/flows_placas.json` si aún no está).

## 3. Imprimir las placas

Usa matrículas del CSV `resultados/bloque_controlado/referencias_60.csv` para que el ground truth sea real. Ejemplos de la propia base:

| Placa | Tipo | Estado en la BD | Caso |
| --- | --- | --- | --- |
| TME584 | Auto | REGISTRADA | C001 |
| DQL519 | Auto | NO REGISTRADA | C003 |
| BRS52M | Moto | REGISTRADA | C008 |
| HGF37N | Moto | NO REGISTRADA | C004 |

Papel opalina/mate, sin laminado, a escala real y con luz fija. Evita reflejo directo sobre la hoja.

## 4. Bloques de prueba

**Bloque A · estático (calibración).** Coloca cada placa 3 s en el encuadre a 0,80 m, 1,15 m y 1,50 m, con ángulos de 0° y 25°. Son las mismas condiciones de las 60 capturas originales, así que el resultado es comparable.

**Bloque B · en movimiento.** Monta la hoja en un cartón y pásala por delante de la cámara sin detenerla. Repite 5 veces cada combinación:

| Velocidad | Tiempo visible aproximado | Repeticiones |
| --- | --- | ---: |
| 0,5 m/s | ~2 s | 5 |
| 1,0 m/s | ~1 s | 5 |
| 2,0 m/s | ~0,5 s | 5 |

Graba con el celular el paso de la placa para saber cuánto tiempo estuvo realmente visible. Es la referencia para decidir si el fallo es de muestreo, de foco/desenfoque o de abstención del OCR.

Anota por intento: placa, distancia, ángulo, velocidad, iluminación, `captura_id` del evento (si hubo), y si el panel mostró la decisión.

## 5. Cerrar y entregar

Detén Uvicorn con **Ctrl+C** para que se cierre la tarea automática y se escriba el CSV pendiente. Los datos quedan en:

```
resultados/locales/evidencias_opalina/metricas-auto-<sesion>.csv
```

Pásame la ruta o el contenido de ese CSV (y el del bloque estático si haces dos sesiones) para analizar: `jpeg_ms`, `deteccion_ms`, `lectura_ms`, `guardado_ms`, `mqtt_ms`, `ciclo_ms`, `intervalo_intentos_ms`, `estado` y `cajas`.
