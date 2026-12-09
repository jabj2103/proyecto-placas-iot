# Plan de mejoras · Inspección del prototipo de placas

Este documento recoge los hallazgos de la inspección del repositorio después del pull del commit `411e57f` (*Implementar captura automática y métricas de campo*, 2026-12-04). Se creó la rama `mejoras/plan-de-trabajo` a partir de `main` para trabajarlos sin mezclar con la línea principal.

## Contexto: qué cambió en el pull

- `outputs/api_placas.py` (+304 líneas): con `PLACAS_CAMARA_URL` definida, el `lifespan` lanza una tarea `asyncio` que solicita `GET /capture` a la ESP32-CAM y analiza el mismo JPEG con el pipeline existente.
- `PasoAutomatico` (`api_placas.py:123-167`): deduplicación por `X-Timestamp`, supresión de lecturas repetidas, rearmado tras 3 cuadros vacíos y conservación de una inconclusa por paso.
- Instrumentación: `PLACAS_AUTO_METRICAS=1` genera `metricas-auto-<sesión>.csv` por lotes cada ~15 s y al apagar.
- `outputs/flows_placas.json`: reintentos de carga de imágenes en el panel.
- `outputs/CameraWebServerPlacas/app_httpd.cpp`: `/capture` expone `X-Timestamp` del frame.
- `work/probar_calidad_jpeg.py` y `work/prueba_camara_ab.py`: scripts de barrido de calidad JPEG y comparación `/capture` frente a `/stream`.
- Documentación actualizada en `README.md` y `outputs/Flujo_API_placas.md`.

Los aciertos del diseño conviene conservarlos: un fotograma en vuelo a la vez, descarte de cuadros vacíos en RAM, backoff ante fallo de cámara y flush de la inconclusa pendiente al apagar (`api_placas.py:1106-1113`).

## Hallazgos priorizados

| ID | Prioridad | Tema | Referencia | Impacto y propuesta |
| --- | --- | --- | --- | --- |
| M1 | Alta | El panel no indica el origen automático | `api_placas.py:901-902`, `outputs/flows_placas.json` (nodo *Actualizar últimas 20 capturas*) | La API envía `origen: "automatico"`, pero el nodo function no lo copia al objeto `captura` y el template usa `origen(simulada)`, que muestra "Origen sin indicar" cuando `simulada` es `false`. **Hecho:** la API envía `origen` también en manual y el panel muestra "Automática" o "Manual". |
| M2 | Alta | La tarea automática puede terminar sin aviso | `api_placas.py:1079`, `api_placas.py:265` | El bucle solo captura `httpx.HTTPError`, `HTTPException` y `cv2.error`. Cualquier `RuntimeError`, `ValueError` o fallo del threadpool mata la tarea sin watchdog; además `lifespan` la espera al apagar y propagaría la excepción. **Hecho:** el bucle captura `Exception` por fase (`error_camara`, `error_analisis`, `error_registro`), registra y continúa; el apagado registra errores sin propagarlos. |
| M3 | Alta | Parámetros nuevos y antiguos hardcodeados | `api_placas.py:38-66`, `60-61`, `1028`, `1038` | `FOTOGRAMAS_VACIOS_PARA_REARMAR`, `ESPERA_EVIDENCIA_INCONCLUSA_S`, timeout HTTP, periodo del resumen, host/puerto/tópico MQTT y umbrales no se pueden ajustar desde fuera mientras otras opciones sí usan variables de entorno. Centralizar la configuración (por ejemplo con `pydantic-settings`) y documentarla en `.env.example`. |
| M4 | Media | El resumen de métricas no cuenta las entregas fallidas | `api_placas.py:1001-1017`, `outputs/Flujo_API_placas.md:22-34` | `informar_metricas_auto` solo cuenta `error_camara` y `error_analisis`; una fila con `mqtt_ok=False` se guardó en disco pero no llegó al panel y no aparece como error. **Parcial:** el resumen ya cuenta MQTT fallido y `error_registro`; sigue pendiente la retención del CSV (una fila por intento, unas 7.000 por hora a 0,5 s). |
| M5 | Media | Conexión MQTT nueva por evento | `api_placas.py:920-928` | `publish.single` abre y cierra una conexión por captura, también en modo automático. Reutilizar un `paho.Client` conectado una vez para reducir `mqtt_ms` y churn de sockets. **Hecho en `47defb0`:** `outputs/mqtt_placas.py` mantiene una conexión y espera el QoS 1. |
| M6 | Media | Arranque frágil y sin health check | `api_placas.py:56-58`, `230-231` | `PLACAS_DB` por defecto apunta a `~/Desktop/ProyectoPlacas/placas.db` y el `SELECT` inicial falla si no existe; sin mensaje claro ni verificación de broker/cámara. **Hecho:** `verificar_base()` valida la ruta y el esquema antes de cargar modelos, con mensaje preciso, y `GET /health` informa del detector, la base, el OCR, MQTT y la cámara automática. |
| M7 | Alta | Sin pruebas automatizadas para la lógica nueva | Repo completo (sin `tests/`, `pyproject.toml` ni CI) | `PasoAutomatico` es puro y testeable. Añadir pytest para dedup por timestamp, supresión de matrícula repetida, rearmado tras 3 vacíos y flush de la inconclusa tras 2 s; integración con `TestClient` y cámara simulada; CI y lint (ruff). |
| M8 | Media | Wi-Fi sin timeout en el firmware | `outputs/CameraWebServerPlacas/CameraWebServerPlacas.ino:118-122` | El `while (WiFi.status() != WL_CONNECTED)` es infinito: credenciales erradas dejan la cámara colgada sin mensaje ni AP de configuración. Añadir timeout, mensaje serial útil y modo AP de rescate. |
| M9 | Baja | Documentación incompleta | `README.md:53-63`, diagrama Mermaid `README.md:9-21` | La tabla de archivos Python no incluye los scripts de `work/` y el diagrama solo muestra la captura manual. Añadir sección de scripts de campo y rama automática al diagrama. |
| M10 | Media | Seguridad y reproducibilidad | `mqtt/mosquitto-placas.conf`, `README.md:123-135`, `requirements.txt` | Broker con `allow_anonymous true`, API sin autenticar y arranque documentado en `0.0.0.0`; dependencias con rangos anchos y PyTorch instalado aparte. Valorar token para `/capturas`, credenciales MQTT y archivo de lock o `pyproject.toml`. |

## Verificación ya realizada

- `python3 -m py_compile` sobre todos los `.py`: correcto.
- Simulación de `PasoAutomatico` extrayendo la clase con `ast`: se confirmaron dedup por timestamp, supresión de lecturas repetidas, rearmado tras tres cuadros vacíos, flush de la inconclusa a los 2 s y flush al rearmar.
- Conteo de `resultados/comparacion_api_60.csv` (120 filas: 60 `fastplate` y 60 `tesseract`) y `resultados/fastplate_60.csv` (53 `EXACTA`, 7 `INCONCLUSA`), coherente con el README.

## Limitaciones de la verificación

El entorno donde se hizo la inspección tiene Python 3.15.2 y no dispone de `huggingface_hub`, `fast_plate_ocr`, `openpyxl`, los pesos del modelo ni una cámara física. Por eso no se ejecutó la repetición de las 60 capturas ni el flujo automático real; esos resultados siguen siendo los documentados en `README.md` y `resultados/`.

## Secuenciación sugerida

1. **Lote A · consistencia y resiliencia:** M1, M2, M6.
2. **Lote B · configuración y observabilidad:** M3, M4, M5.
3. **Lote C · calidad y campo:** M7, M8, M9, M10.

Cada lote puede cerrarse en un commit independiente; no se debe publicar nada automáticamente. Los datos y las conclusiones de este documento se mantienen con fechas y cifras reales del repositorio.

## Avances en `mejoras/plan-de-trabajo` (2026-12-04)

- **M5 atacado:** `outputs/mqtt_placas.py` mantiene una sola conexión MQTT y espera la confirmación QoS 1; `api_placas.py` la reutiliza y la cierra al apagar. Ya no se abre un socket por captura.
- **Instrumentación nueva:** el CSV automático incorpora `deteccion_ms` (YOLO, incluida la segunda escala) y `lectura_ms` (recorte, OCR y SQLite), y la consola informa sus promedios. `work/medir_etapas.py` replaya las 60 capturas para obtener las mismas etapas sin cámara.
- **Medición con cámara real (2026-12-04):** ESP32-CAM AI Thinker en `192.168.1.24`, SXGA, placa sintética `TME584` mostrada en pantalla. CSV `resultados/locales/evidencias_opalina/metricas-auto-ac72a2c557.csv` (1.243 filas). Con la placa quieta se obtuvieron 11 lecturas `REGISTRADA`: detección mediana **102 ms**, OCR **20 ms**, guardado de evidencia **9 ms**, MQTT **0,7 ms**, pero `jpeg_ms` mediana **4.809 ms** con pico de **17.902 ms**. Con la placa en movimiento (visible ~1,3 s por paso) solo **1 de 46 fotogramas** llegó a detectarla, y quedó inconclusa porque ese JPEG tardó **5.005 ms**. Con poca luz una captura tardó **17,7 s**.
- **Conclusión:** el cuello está en la adquisición del JPEG (cámara/enlace/exposición), no en YOLO, el OCR, el guardado ni MQTT. Mover la publicación antes del guardado no aporta: juntos suman ~10 ms. Descartados como causa principal: resolución (incluso QVGA es lenta), stream abierto, y el Wi-Fi del portátil (-41 dBm); el ping a la cámara pierde el 86 % de paquetes. Se añadió `PLACAS_CAMARA_TIMEOUT_S` porque el timeout fijo de 3 s descartaba fotogramas lentos.
- **A/B del orden de escalas de YOLO (`work/comparar_escalas.py`):** sobre las 60 capturas controladas, `640,320` dio 57 exactas / 3 inconclusas con detección mediana de 508,7 ms; `320,640` dio **60 exactas / 0 inconclusas** con 450,2 ms. En 8 casos el tamaño 320 no detectó y se usó 640 como respaldo; no aparecieron lecturas incorrectas. Se adoptó `320,640` como orden por defecto, configurable con `PLACAS_YOLO_ORDEN` para poder revertirlo.
- **Herramienta de campo:** `work/ajustar_camara.py` fija resolución, calidad, exposición y AGC por HTTP y cronometra `/capture` directo, para ajustar iluminación sin arrancar la API.
- **Siguiente paso:** atacar `jpeg_ms` con iluminación fija y exposición manual corta (`work/ajustar_camara.py`), resolver el enlace Wi-Fi de la ESP32-CAM y evaluar un trigger por sensor o una cámara más rápida. Revisar `work/analizar_metricas.py` sobre este CSV. Estas cifras son de laboratorio en casa, no de la puerta de la universidad.

## Avances del Lote A (2026-12-09)

- **M1 cerrado:** `analizar_captura` envía `origen: "manual"` o `"automatico"` en cada decisión; el nodo function de `flows_placas.json` propaga el campo y el panel muestra **Manual** o **Automática**. Las decisiones simuladas siguen mostrando **Simulada**.
- **M2 cerrado:** el bucle automático captura `Exception` y marca el estado por fase (`error_camara`, `error_analisis`, `error_registro`), con aviso en consola y reintento; `CancelledError` no se intercepta. El apagado espera la tarea y registra cualquier error del cierre sin propagarlo. El resumen de métricas cuenta también los eventos con `mqtt_ok=false`.
- **M6 cerrado:** `verificar_base()` comprueba la existencia de `PLACAS_DB`, la tabla `placas` y la columna `placa` antes de cargar modelos, con mensajes precisos. `GET /health` informa de detector, base, motor OCR, conexión MQTT y estado del bucle automático; `PublicadorMQTT.esta_conectado()` expone el estado sin abrir conexiones nuevas.
- **Verificación:** `py_compile` correcto, JSON del flow válido y arnés temporal con stubs que confirmó los tres puntos: origen manual/automático, preflight con base ausente y con esquema inválido, `/health` en `ok`, y un bucle que recibió un `RuntimeError` inesperado, siguió con la siguiente iteración y terminó limpio. No se usaron modelos reales ni cámara física.
- **Queda del Lote A:** nada. Para el Lote B siguen abiertos M3 (parcial: ya existen `PLACAS_CAMARA_TIMEOUT_S` y `PLACAS_YOLO_ORDEN`), M4 (retención del CSV) y la instrumentación general.

## Verificación empírica (2026-12-09)

- Se usó el entorno virtual del repositorio (`.venv`, Python 3.12.13) con los modelos y dependencias disponibles, no el Python del sistema.
- Regresión de las 60 capturas con `outputs/Repetir_60_FastPlate.py`: **60/60 exactas, 0 incorrectas, 0 inconclusas**, mediana de 576,8 ms en la API. El CSV quedó en `resultados/locales/`, carpeta ignorada por Git.
- A/B del orden de escalas con `work/comparar_escalas.py` en el mismo entorno: con `640,320` se obtuvieron 57/60 exactas, 3 inconclusas, detección mediana de 629,7 ms y total de 686,8 ms; con `320,640` se obtuvieron **60/60 exactas, 0 inconclusas, detección de 561,2 ms y total de 616,9 ms**. En 8 casos hizo falta la segunda escala. La diferencia absoluta frente a la medición anterior (450,2 ms / 508,7 ms) se debe al entorno y la carga, pero la dirección del cambio se confirma: más exactitud y alrededor de un 10 % menos de tiempo.
- Se corrigió un regreso detectado al ejecutar las pruebas: `Repetir_60_FastPlate.py` y `work/probar_calidad_jpeg.py` parcheaban `publish.single`, que dejó de existir al introducir `PublicadorMQTT`. Ahora parchean `publicador_mqtt.publicar`.
- La prueba con cámara física y broker reales se hizo después, en vivo, y quedó registrada en la sección siguiente.

## Prueba en vivo con cámara real (2026-12-09)

- Cámara en `192.168.1.20` (antes se buscaba en `.24`); se fijó `framesize=11` (1280×720) por `/control` y se levantaron Mosquitto, Node-RED (con `@flowfuse/node-red-dashboard` y `outputs/flows_placas.json`) y la API con captura automática.
- Con la hoja 1 impresa (`outputs/Patrones_placas_2_por_hoja.pdf`) frente a la cámara se leyó `VFK362` como **REGISTRADA** con `origen: "automatico"`, publicada una sola vez por MQTT y deduplicada en fotogramas siguientes; en la sesión se acumularon decenas de lecturas `REGISTRADA` y `NO REGISTRADA` según la placa mostrada.
- **Cuello confirmado en vivo:** en 592 intentos el ciclo mediano fue 2.866,8 ms con `jpeg_ms` mediano de 2.738,5 ms (JPEG ~49 KB a `quality=10`), frente a detección mediana de 59,5 ms en fotogramas sin placa. El rearme tras 3 vacíos rondaba 9 s en mediana y se disparaba a ~20 s con picos de JPEG de hasta 19 s.
- **Ajuste de cámara:** con `quality=30` por `/control` el JPEG bajó a ~24,5 KB y las medianas pasaron a `jpeg_ms` 1.149,4 ms y ciclo 1.223,1 ms (27 fotogramas), sin errores. Es un ajuste en tiempo de ejecución: si la ESP32-CAM se reinicia o se reprograma vuelve a los valores del firmware, así que conviene fijarlo en el sketch (ver issue del firmware, M8/#5).
- **Rearme configurable (avance parcial de M3/#2):** `PLACAS_AUTO_REARME_FOTOGRAMAS` (defecto 3) fija los fotogramas vacíos consecutivos para rearmar; la sesión en vivo se reinició con `2`, de modo que retirar la placa y volver a mostrarla queda muy por debajo de los 10 s de espera buscados. Verificado con arnés temporal: supresión de repetidas y nuevo evento tras 2 y tras 3 vacíos, y rechazo de valores inválidos. En la sesión en vivo el ciclo mediano bajó a ~2,0 s (últimos 60 intentos), así que el rearme típico ronda los 4 s.
- **Monitor rediseñado (2026-12-09):** `outputs/flows_placas.json` reconstruye el panel como una consola operativa sobria: última lectura con matrícula grande en fuente monoespaciada tabular, decisión con marcador de color, metadatos (origen, motor OCR, confianza OCR/detector, procesamiento e ID), evidencia con enlace directo a cada imagen e historial en tabla con columna de origen propia. Rendimiento y accesibilidad: formateadores `Intl` creados una vez en `data()`, imágenes con dimensiones, `lazy`/`async`/`fetchpriority`, `content-visibility` en filas, solo tipografía del sistema (sin fuentes externas), foco visible, respeto de `prefers-reduced-motion` y un único anuncio `aria-live` para lectores de pantalla. El nodo function ahora propaga `confianza_ocr`, `confianza_detector` y `ocr` validados desde el payload MQTT. Verificado en Chrome headless vía CDP en escritorio (1280 px) y móvil (390 px), con un evento real y eventos de prueba, sin errores de consola. Nota técnica: el parser de Dashboard 2 solo acepta el script del template como un único `export default {...}`, así que las constantes deben ir dentro de `data()` y no antes del `export`.
- **Distancia 1,5-2 m (2026-12-09):** a unos 2 m de la hoja impresa (18,3 cm de ancho) el pipeline normal `320,640 @0,25` no detectó la placa en 6 fotogramas. Se agregó un rescate acotado en `procesar_captura`: si las escalas normales no encuentran cajas, YOLO busca candidatas a `960 @0,08` con forma de placa (ancho ≥100 px, alto ≥25 px y aspecto 1,8-4,5); solo cuentan si el OCR lee un formato válido, y si ninguna pasa el fotograma sigue como vacío para no bloquear el rearme. Además, cuando FastPlateOCR no acepta el recorte directo, `leer_recorte_fastplate` prueba recortes interiores del 10 %, 14 % y 18 % (fuera borde, tornillos y texto inferior, que a distancia se leían como un carácter extra) y conserva la mejor lectura válida. Verificado offline: los fotogramas reales a 2 m `VFK362` y `DQL519` se aceptan tras el rescate (OCR 0,997 y 0,999), los fallos previos a ~50 cm (`643` y `650`) también se corrigen, una imagen sin placa no produce eventos y el corpus controlado sigue en **60/60** con `320,640`. En vivo, tras reiniciar la API, la sesión registró `DQL519` a esa distancia con detector de rescate 0,3195 y OCR 0,9973. Nota: en exteriores con malla/reja el JPEG sigue siendo grande (~65-130 KB) y domina el tiempo de captura; el procesamiento nuevo aporta ~0,3-2,3 s según haya rescate.
