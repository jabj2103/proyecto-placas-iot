# Reconocimiento de placas · Proyecto IoT Edge

Se desarrolló este prototipo académico para reconocer matrículas de automóviles y motocicletas con una ESP32-CAM AI Thinker y un portátil.

## Flujo según el motor OCR

Se selecciona un motor al iniciar la misma API. Los comandos de este README usan **FastPlateOCR**. Para usar **Tesseract**, se inicia la API con `PLACAS_OCR_MOTOR=tesseract`.

```mermaid
flowchart TD
    A["ESP32-CAM envía el JPEG al pulsar Capturar y enviar"] --> B["FastAPI valida la imagen y YOLO localiza la placa"]
    B --> C{"Motor configurado"}
    C --> F["FastPlateOCR lee el recorte en color"]
    C --> T["Tesseract lee vistas preprocesadas"]
    F --> D{"¿Se acepta la matrícula?"}
    T --> D
    D -->|Sí| S["Consulta exacta en SQLite"]
    D -->|No| N["NO CONCLUYENTE"]
    S --> P["Se guarda la evidencia y se publica la decisión por MQTT"]
    N --> P
```

En la captura manual con cualquiera de los dos OCR, la cámara envía el JPEG a `POST /capturas`. Se intenta obtener un recorte de una sola placa con YOLO y OpenCV. Si YOLO no detecta ninguna, se devuelve `NO CONCLUYENTE`. En el modo automático, el portátil solicita las fotos a la cámara y usa el mismo procesamiento.

### FastPlateOCR · recorte en color

1. El recorte de YOLO se convierte de **BGR a RGB** y se entrega directamente a FastPlateOCR.
2. Se acepta una matrícula con formato como `ABC123` o `ABC12D` si el carácter con menor confianza alcanza `0.70`.
3. Si queda por debajo del umbral, el formato es inválido o quedan varias placas candidatas que no se pueden agrupar, se devuelve `NO CONCLUYENTE`.

### Tesseract · lectura con preprocesamiento

1. Se convierte el recorte a escala de grises, se amplía y se binariza. Si hace falta, se prueban la franja superior, una vista de los caracteres sobre fondo amarillo y una vista rectificada si se encontraron las esquinas.
2. Se acepta la lectura cuando hay una única matrícula con formato válido y confianza de al menos `0.70`. Las lecturas válidas y confiables que se contradicen quedan como `NO CONCLUYENTE`.
3. Con `PLACAS_OCR_LATERAL=1`, se puede reintentar una captura inconclusa si hay detecciones y Tesseract no produjo lecturas confiables en conflicto. Se rectifica la perspectiva y se exige que Tesseract lea la misma matrícula en al menos dos vistas y que EasyOCR confirme esa lectura.

**Salida de ambos modos.** Si se acepta la matrícula, se busca una coincidencia exacta en SQLite. Se devuelve `REGISTRADA` si existe o `NO REGISTRADA` si no está en la base. Se guarda la evidencia y se publica la decisión por MQTT para Node-RED, incluidas las capturas inconclusas. El panel consulta las imágenes a través de la API.

## Resultados de las 60 capturas

Se tomaron 60 fotos en casa con la ESP32-CAM en SXGA (1280 × 1024). Las matrículas sintéticas se mostraron en pantalla con luz fija. Se hicieron pruebas a 0,80 m, 1,15 m y 1,50 m, con ángulos de 0° y 25°. Para comparar los motores, se reenviaron los mismos JPEG a la API.

| Ensayo | Exactas | Incorrectas aceptadas | Inconclusas | Exactas a 25° |
| --- | ---: | ---: | ---: | ---: |
| Capturas originales con Tesseract | 18/60 | 4 | 38 | 0/30 |
| Repetición con Tesseract y confirmación de EasyOCR | 24/60 | 4 | 32 | 6/30 |
| Repetición con FastPlateOCR | **53/60** | **0** | **7** | **24/30** |

Se eligió FastPlateOCR para el arranque de ejemplo porque dio **53 lecturas exactas de 60 (88,3 %)** con el recorte YOLO en color. En los siete casos inconclusos se detectaron varias cajas candidatas y la API se abstuvo porque no pudo asociarlas a una sola placa. Al comparar los mismos JPEG, la mediana de procesamiento dentro de la API fue de **139,2 ms** con FastPlateOCR y **1.813,6 ms** con Tesseract y confirmación de EasyOCR. En una repetición aparte de FastPlateOCR se obtuvo una mediana de **109,2 ms**. El desempeño con vehículos se validó después, el 4 de diciembre de 2026, en una prueba automática en el parqueadero de la Universidad de Cartagena (843 fotos analizadas de 1.137 solicitudes, a 1280 × 1024); esas cifras corresponden a la versión evaluada en campo y se detallan en el informe del proyecto.

### Mejora del orden de escalas de YOLO

Con [`comparar_escalas.py`](work/comparar_escalas.py) se repitieron las mismas 60 JPEG con ambos órdenes de entrada del detector, en una sola sesión y por eso directamente comparables:

| Orden de escalas | Exactas | Inconclusas | Detección mediana | Pipeline mediano |
| --- | ---: | ---: | ---: | ---: |
| `640,320` (anterior) | 57/60 | 3 | 508,7 ms | 539,5 ms |
| `320,640` (actual) | **60/60** | **0** | **450,2 ms** | **483,7 ms** |

La detección bajó **58,5 ms (11,5 %)** y el pipeline completo **55,8 ms (10,3 %)**, sin lecturas incorrectas. En ocho casos el tamaño 320 no detectó la placa y se usó 640 como respaldo. El orden se controla con `PLACAS_YOLO_ORDEN`, cuyo valor por defecto es ahora `320,640`. Estas cifras no reemplazan los 139,2 ms del ensayo original: se midieron en otra sesión y con otra carga de CPU.

Para placas pequeñas o lejanas, si `320,640` no encuentra cajas la API intenta un rescate a `960` con confianza `0.05` y filtros de forma; la candidata solo se acepta si el OCR lee un formato válido. Si ese rescate tampoco acepta, un último recurso por contorno busca rectángulos con forma de placa (amarillo HSV y bordes genéricos) y solo cuenta una lectura OCR firme. Cuando FastPlateOCR no acepta el recorte directo, prueba recortes interiores del 10 %, 14 % y 18 %, deteniéndose si una lectura alcanza 0,90. Esto no cambió el corpus controlado (sigue en 60/60 con `320,640`), permitió leer en vivo las hojas impresas a unos 2 m y, en pruebas offline, acepta la misma hoja a 3 m en HD/XGA/SVGA.

[`comparacion_api_60.csv`](resultados/comparacion_api_60.csv) es el **CSV principal** para comparar los dos motores por caso. El índice de [`resultados/`](resultados/) indica cuándo consultar el segundo CSV y dónde están el Excel diligenciado, los registros y las fotos.

## Qué hace cada archivo Python

| Archivo | Función |
| --- | --- |
| [`preparar_modelos.py`](preparar_modelos.py) | Prepara los pesos de YOLO y FastPlateOCR antes del primer arranque. |
| [`api_placas.py`](outputs/api_placas.py) | Recibe la foto, detecta y lee la placa, consulta SQLite, guarda la evidencia y publica el resultado. La API se inicia con Uvicorn. |
| [`Repetir_60_FastPlate.py`](outputs/Repetir_60_FastPlate.py) | Vuelve a procesar las 60 fotos con FastPlateOCR y genera un CSV nuevo. Se puede ejecutar sin cámara ni servicios Docker. |
| [`Captura_guiada_placas.py`](outputs/Captura_guiada_placas.py) | Permite tomar fotos nuevas desde una ventana y guarda la decisión, el tiempo de ida y vuelta y el ID en una copia de la planilla. |
| [`Importar_resultados_placas.py`](outputs/Importar_resultados_placas.py) | Completa campos vacíos en una copia de una planilla que ya tiene IDs de captura. Cruza cada ID con su diagnóstico y recupera el tiempo total si se proporciona un archivo HAR del navegador. Es opcional. |
| [`medir_etapas.py`](work/medir_etapas.py) | Reenvía las 60 JPEG a `POST /capturas` y resume mediana, media y p90 de `procesamiento_ms`, `deteccion_ms` y `lectura_ms`. Requiere la API, Mosquitto y los modelos arrancados; escribe en `resultados/locales/`. |
| [`analizar_metricas.py`](work/analizar_metricas.py) | Resume los CSV de captura automática, agrupa fotogramas en pasos y muestra cuántos cuadros se capturaron por vehículo. |
| [`PROTOCOLO_PRUEBA_OPALINA.md`](work/PROTOCOLO_PRUEBA_OPALINA.md) | Protocolo para probar con placas impresas en papel mate: configuración, arranque, bloques estático y en movimiento. |
| [`comparar_escalas.py`](work/comparar_escalas.py) | A/B de los órdenes `640,320` y `320,640` de YOLO sobre las 60 capturas: exactitud y tiempo de detección. |
| [`prueba_estres_fila.py`](work/prueba_estres_fila.py) | Simula 10 vehículos separados 1 m: mide `/capture` + API en vivo y replay de 10 matrículas conocidas; pausa y restaura la captura automática. Escribe un CSV en `resultados/locales/`. |
| [`barrido_camara_tiempo.py`](work/barrido_camara_tiempo.py) | A/B de resolución, calidad y exposición por `/control`: 10 capturas por configuración con `jpeg_ms`, `api_ms` y ciclo. |
| [`validar_resolucion_ocr.py`](work/validar_resolucion_ocr.py) | Re-encodea las 60 capturas controladas a cada resolución/calidad y comprueba exactitud del OCR antes de fijar la cámara. |
| [`ajustar_camara.py`](work/ajustar_camara.py) | Fija resolución, calidad, exposición y AGC de la ESP32-CAM por HTTP y cronometra `/capture` directo. |

El recorrido de una foto se describe en [Flujo de la API](outputs/Flujo_API_placas.md). Los controles de cámara están en [`CameraWebServerPlacas/`](outputs/CameraWebServerPlacas/). El broker y Node-RED se configuran en [`compose.yaml`](compose.yaml) y el panel se importa con [`flows_placas.json`](outputs/flows_placas.json). Se incluyó una [planilla vacía](outputs/Protocolo_pruebas_placas_luz_fija.xlsx) para nuevas pruebas.

## Instalación en el portátil

Usa Python 3.11, Docker con Compose y Arduino IDE para programar la cámara. Todos los comandos parten de la raíz de este repositorio. El comando de PyTorch instala la edición CPU.

**Windows · PowerShell**

```powershell
py -3.11 -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
& $python -m pip install -r requirements.txt
& $python preparar_modelos.py
```

**Linux · Bash**

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
python -m pip install -r requirements.txt
python preparar_modelos.py
```

En Debian o Ubuntu, la edición de Python que uses debe incluir `venv`. Si `import cv2` indica que falta `libGL.so.1`, instala `libgl1` con tu gestor de paquetes. La herramienta de captura guiada requiere Tkinter, normalmente instalado con `python3-tk`.

`preparar_modelos.py` descarga `best.pt` a la caché de Hugging Face y el modelo `cct-s-v2-global-model` de FastPlateOCR a `work/ocr_comparacion/modelos/fastplate`. La preparación necesita Internet. La inferencia del prototipo se ejecuta en el portátil. Versiones de referencia de la repetición en Windows · Python 3.11.3, PyTorch 2.15.0 CPU, Ultralytics 8.4.203, OpenCV 5.0.0.93, FastPlateOCR 1.1.0 y ONNX Runtime 1.32.0. [Detector](https://huggingface.co/Koushim/yolov8-license-plate-detection) · [FastPlateOCR](https://ankandrew.github.io/fast-plate-ocr/latest/reference/inference/hub/)

## Repetir las 60 capturas sin cámara

**Windows**

```powershell
& $python .\outputs\Repetir_60_FastPlate.py
```

**Linux**

```bash
python outputs/Repetir_60_FastPlate.py
```

Para repetir la prueba se reenvían los JPEG originales a `POST /capturas` con el cliente local de FastAPI, se consulta la base de prueba en modo lectura y se comparan los seis caracteres con la referencia. Se simula el envío a MQTT y las evidencias se generan en una carpeta temporal. El CSV nuevo queda en `resultados/locales/`, que Git ignora.

## Arrancar el sistema con la cámara

1. Inicia los servicios con `docker compose up -d`. Si ya estás ejecutando Mosquitto o Node-RED en los puertos `18884` o `1880`, usa los servicios existentes con la misma configuración o libera esos puertos antes de iniciar Compose.
2. En [el editor de Node-RED](http://127.0.0.1:1880), abre **Manage palette → Install** e instala `@flowfuse/node-red-dashboard`. Importa `outputs/flows_placas.json` desde **Import** y pulsa **Deploy**. Abre [el panel de placas](http://127.0.0.1:1880/dashboard/placas) en el mismo portátil que ejecuta la API.

Para abrir el panel desde el teléfono (misma LAN o Tailscale), define `PLACAS_BIND=0.0.0.0` en un `.env` local antes de `docker compose up -d`, arranca la API con `--host 0.0.0.0` y `PLACAS_CORS_ORIGENES=http://<IP-Tailscale-del-PC>:1880`. El panel construye la URL de la API con el host desde el que se abrió, y `/evidencias` solo sirve imágenes a clientes de redes locales (loopback, LAN privada o Tailscale).
3. Abre una terminal en la raíz del repositorio y arranca la API con los comandos de tu sistema. La configuración de ejemplo usa FastPlateOCR, la base sintética y una carpeta nueva para las evidencias.

   **Windows · PowerShell**

   ```powershell
   $python = '.\.venv\Scripts\python.exe'
   $env:PLACAS_DB = Join-Path $PWD 'resultados/bloque_controlado/placas_controlado.db'
   $env:EVIDENCIAS_DIR = Join-Path $PWD 'resultados/locales/evidencias'
   $env:PLACAS_FASTPLATE_DIR = Join-Path $PWD 'work/ocr_comparacion/modelos/fastplate'
   $env:PLACAS_OCR_MOTOR = 'fastplate'
   & $python -m uvicorn api_placas:app --app-dir outputs --host 0.0.0.0 --port 8000
   ```

   **Linux · Bash**

   ```bash
   . .venv/bin/activate
   export PLACAS_DB="$PWD/resultados/bloque_controlado/placas_controlado.db"
   export EVIDENCIAS_DIR="$PWD/resultados/locales/evidencias"
   export PLACAS_FASTPLATE_DIR="$PWD/work/ocr_comparacion/modelos/fastplate"
   export PLACAS_OCR_MOTOR=fastplate
   python -m uvicorn api_placas:app --app-dir outputs --host 0.0.0.0 --port 8000
   ```

4. En `outputs/CameraWebServerPlacas`, copia `config_ejemplo.h` como `config_local.h`. Completa el nombre de tu Wi‑Fi, su contraseña y la URL de la API en esa copia. Usa la IP del portátil que alcanza la cámara, por ejemplo `http://192.168.1.20:8000/capturas`. Git ignora `config_local.h`. Abre `CameraWebServerPlacas.ino` en Arduino IDE y selecciona **AI Thinker ESP32-CAM** del paquete de placas ESP32 de Espressif. La versión de referencia del paquete es `3.3.10`.
5. Carga el sketch, abre el monitor serie a `115200` y entra a la IP que imprime la cámara. Cámara y portátil deben estar en la misma red de pruebas. Selecciona **SXGA (1280 × 1024)** para replicar el bloque y detén el stream antes de pulsar **Capturar y enviar**. La respuesta JSON debe indicar `ocr: "fastplate"`. El evento llega a `iot/final/placas/decisiones` y el panel muestra la imagen anotada y el recorte cuando estén disponibles. Las evidencias nuevas quedan en `resultados/locales/evidencias`.

### Prueba con hotspot del teléfono (cámara + PC fuera de casa)

El firmware soporta **dos redes**: el **hotspot del teléfono** (prioridad 1) y la red de casa (prioridad 2). Para probar el sistema fuera de casa con datos móviles:

1. **Configura el hotspot** en tu teléfono (con el nombre y la clave que configures en `config_local.h`, paso 3).
2. **Conecta el PC al hotspot** y averigua su IP en esa red (Linux/macOS: `ip -4 addr show scope global | grep -v docker | grep inet`; Windows: `ipconfig`). En la prueba del 2026-12-10 el PC quedó en `10.145.125.216` y la cámara en `10.145.125.154` (la IP de la cámara la asigna el teléfono por DHCP y puede variar: búscala en la red del hotspot o en el monitor serie, y apúntala en `PLACAS_CAMARA_URL` al arrancar la API).
3. **Edita `config_local.h`** (ignorado por Git) con la IP del PC en el hotspot y los datos de ambas redes:
   ```cpp
   #define PLACAS_WIFI_SSID_PRIMARY "TU_RED_WIFI"
   #define PLACAS_WIFI_PASSWORD_PRIMARY "TU_CLAVE_WIFI"
   #define PLACAS_WIFI_SSID_SECONDARY "TU_HOTSPOT_SSID"
   #define PLACAS_WIFI_PASSWORD_SECONDARY "TU_HOTSPOT_PASS"
   #define PLACAS_API_URL "http://IP_DEL_PORTATIL:8000/capturas"
   ```
   La cámara intenta **primero el hotspot**; si no lo encuentra, salta a la red de casa. Las dos credenciales quedan grabadas en el firmware, así que no hay que reflashear al volver a casa.
4. **Flashea la cámara** con el sketch actualizado.
5. **Enciende la cámara** con la powerbank (5 V / 2 A, cable corto). El monitor serie mostrará a qué red se conectó y su IP.
6. **En el PC**, arranca la API y los servicios como de costumbre. La API ya escucha en `0.0.0.0:8000` y acepta clientes de la LAN del hotspot. El dashboard se abre desde el teléfono por Tailscale: `http://100.111.108.82:1880/dashboard/placas` (tu IP Tailscale puede variar; mira `tailscale ip -4` en el PC).
7. **Consumo de datos**: a SVGA `quality=40` cada foto pesa ~20–40 KB. En modo automático (1 foto cada 2 s) son ~50–100 MB/hora. Ajusta el intervalo si tu plan de datos es limitado.

### Inicio y apagado rápidos para demostración (Linux)

Con todo ya preparado una vez (`.venv`, modelos con `preparar_modelos.py`, firmware grabado y `.env` local con `PLACAS_BIND=0.0.0.0`), la demostración se levanta y se apaga con dos scripts de la raíz del repositorio:

```bash
./iniciar_demo.sh   # detecta las IP del PC y de la cámara, levanta Docker + API y activa automática y audio del servidor
./apagar_demo.sh    # detiene la API y los contenedores, sin borrar evidencias ni datos
```

`iniciar_demo.sh` localiza la ESP32-CAM en la red del hotspot (IP indicada con `--camara-ip`, la última conocida o un barrido de la subred buscando `/status`), reutiliza la API si ya está sana (`--reiniciar-api` la arranca de nuevo) y deja el registro de arranque en `/tmp/placas-demo/api.log`. Con `./iniciar_demo.sh --help` se muestra el detalle de opciones.

### Probar el sistema en otro PC o en otra red

Los scripts de inicio y apagado cubren el arranque en un PC Linux ya preparado. En un equipo nuevo, o con otra Wi-Fi/hotspot, hay una preparación previa de una sola vez:

1. **Código y dependencias.** Clona el repositorio, cambia a la rama del PR (`mejoras/plan-de-trabajo`), crea el entorno virtual, instala `requirements.txt` y ejecuta `preparar_modelos.py` una vez (descarga los modelos; necesita internet). Necesitas Docker con Compose en ejecución. En Windows sigue los pasos manuales de PowerShell de este README (o usa WSL2), porque los scripts asumen Linux (`ip`, `ss`, `xargs`). La base de prueba ya viene en el repo; para registrar otras placas, inserta filas en la tabla `placas` de `resultados/bloque_controlado/placas_controlado.db` (solo guarda la matrícula).
2. **Primera vez en Node-RED.** Los scripts **no** importan el flujo: la primera vez debes hacer `docker compose up -d`, instalar `@flowfuse/node-red-dashboard` desde **Manage palette**, importar `outputs/flows_placas.json` y pulsar **Deploy**. Si además quieres abrir el panel desde el teléfono u otro equipo, crea antes un `.env` local (ignorado por Git) con `PLACAS_BIND=0.0.0.0`.
3. **Cámara con tus propias redes.** Copia `outputs/CameraWebServerPlacas/config_ejemplo.h` como `config_local.h` y completa ahí: red **secundaria** = hotspot de tu teléfono, red **primaria** = Wi-Fi de tu casa, y `PLACAS_API_URL` con la IP que tendrá el PC en la red de pruebas. Flashea el sketch en **AI Thinker ESP32-CAM**. La ESP32-CAM solo admite **2,4 GHz**: si usas hotspot, configúralo en banda 2,4 GHz. La cámara elige red solo al arrancar/reiniciar (hotspot primero; si no está, la casa), así que si cambias un SSID, una clave o la IP del PC del modo manual, hay que reflashear.
4. **Escenario de prueba.** El PC y la cámara deben estar en la **misma red y alcanzarse entre sí** (sin aislamiento de clientes ni *AP isolation*). En tu casa: misma LAN y `./iniciar_demo.sh`, que descubre la cámara buscando `/status` en la subred. Con tu hotspot: conecta el PC a tu hotspot, enciende la cámara y ejecuta `./iniciar_demo.sh` (añade `--camara-ip <IP>` si quieres fijar la que le asignó el DHCP). Las IP por DHCP pueden variar entre sesiones: no dependas de la IP de otra prueba.
5. **Uso y apagado.** Abre la URL del panel que imprime el script (deja el volumen del PC arriba: el único audio es el del servidor) y, al terminar, `./apagar_demo.sh`.

Problemas típicos en otro entorno: si no encuentra la cámara, revisa que esté encendida, en la misma red, en 2,4 GHz y sin aislamiento (también puedes ver su IP en el router/hotspot o en el monitor serie); si el panel se ve vacío, falta importar el flujo (paso 2); si el teléfono abre el panel pero no cargan las imágenes, revisa `PLACAS_BIND`, la IP actual del PC en `PLACAS_CORS_ORIGENES` y el firewall (puertos `8000` y `1880`). Con datos móviles, el modo automático consume unos 50–100 MB/h a SVGA `quality=40`.

Para usar Tesseract, instala el ejecutable con el idioma `eng`, establece `PLACAS_OCR_MOTOR=tesseract` y reinicia Uvicorn. Si el ejecutable queda fuera del `PATH`, configura `TESSERACT_EXE` con su ruta. La confirmación lateral requiere además `easyocr==1.7.2`, sus pesos de inglés en caché y `PLACAS_OCR_LATERAL=1`. La consola de la API indica el modo activo en las respuestas.

Para iniciar la captura guiada, usa `& $python .\outputs\Captura_guiada_placas.py` en PowerShell o `python outputs/Captura_guiada_placas.py` desde el entorno activado en Linux. Crea `resultados/locales/`, copia allí la planilla vacía, selecciónala en la ventana e indica la IP de CameraWebServer. Si elegiste una ruta de evidencias distinta de `resultados/locales/evidencias`, configura el mismo `EVIDENCIAS_DIR` en la terminal que abre la herramienta.

## Probar la captura automática

1. En CameraWebServer, encuadra con el stream a baja resolución, selecciona **SXGA (1280 × 1024)** y pulsa **Stop Stream**. Conecta cámara y portátil a la misma red. La captura automática usa el `/capture` de CameraWebServer, así que puedes usar el sketch que ya está cargado.
2. Copia las variables del arranque con FastPlateOCR de arriba y añade las siguientes. Cambia la IP por la que abre CameraWebServer. Si la API ya está abierta, detenla con **Ctrl+C**. Ejecuta el comando de Uvicorn después de configurar todas las variables.

   **Windows**

   ```powershell
   $env:PLACAS_CAMARA_URL = 'http://192.168.1.65'
   $env:EVIDENCIAS_DIR = Join-Path $PWD 'resultados/locales/evidencias_automaticas'
   ```

   **Linux**

   ```bash
   export PLACAS_CAMARA_URL='http://192.168.1.65'
   export EVIDENCIAS_DIR="$PWD/resultados/locales/evidencias_automaticas"
   ```

3. Cuando la consola muestre `Recibiendo JPEG de la cámara`, presenta una placa de ensayo. Comprueba que en Node-RED aparece un evento `auto-…` etiquetado como **Automática**, con su foto y recorte. Las capturas manuales se etiquetan como **Manual**. Sostén la placa unos segundos para comprobar que queda un evento y luego retírala unos segundos antes de volver a mostrarla.

Se solicita una foto a la vez, con un intervalo objetivo de **0,5 s** entre solicitudes. La frecuencia real depende del tiempo de descarga y procesamiento. Se puede ajustar con `PLACAS_AUTO_INTERVALO_S`. Se descartan de RAM las fotos vacías. Una lectura válida registra el mismo JPEG que se analizó. Se omiten las lecturas repetidas de una matrícula hasta que pasen tres fotos consecutivas sin detección (ajustable con `PLACAS_AUTO_REARME_FOTOGRAMAS`, por ejemplo `2` para rearmar antes); se puede registrar otra matrícula durante ese mismo paso. Si hay detección pero ninguna lectura válida, se guarda como máximo una foto inconclusa por paso para revisar el fallo.

Con `PLACAS_AUDIO_SERVIDOR=1`, cada evento suena por el altavoz del computador de la API: el primer registro de una placa **registrada** tras el rearme se anuncia como ingreso (saludo según la hora y «Ingreso registrado, placa …. Bienvenido.») y el siguiente de la misma placa como salida («Gracias por preferirnos. Buenas tardes/noches»); una placa **no registrada** se anuncia como «Acceso denegado. La placa … no está registrada» y una lectura **no concluyente** como «No se pudo confirmar la placa …. Lectura no concluyente, intente de nuevo» (o «No se identificó la placa» si no hubo lectura válida). La placa deletreada va al medio de la frase, nunca al final: la voz neuronal a veces atenúa su última letra al cerrar la oración, así que después de la matrícula siempre van una o dos palabras más. La voz preferida es una voz neuronal femenina en español con Piper (`es_MX-claude-high`): instálala con `requirements.txt` y descárgala con `preparar_modelos.py` (queda en `outputs/modelos/piper/`, ignorado por Git), colócala en `~/.local/share/proyecto-placas/piper/` o apunta `PLACAS_AUDIO_PIPER_MODELO` a tu `.onnx`; si Piper no está disponible se usa como respaldo una variante femenina de `espeak-ng`. El panel muestra el movimiento en las registradas. El único audio es el del altavoz del computador de la API, controlado con el botón **Audio servidor**: la voz del navegador se retiró del panel tras comprobar en Android que los anuncios automáticos no sonaban de forma fiable, y basta con oírlos en el PC. El estado ingreso/salida vive en memoria y se reinicia al reiniciar la API.

Para medir el rendimiento de la captura automática, añade `$env:PLACAS_AUTO_METRICAS = '1'` en PowerShell o `export PLACAS_AUTO_METRICAS=1` en Bash antes de iniciar Uvicorn. La consola muestra los tiempos medios de descarga del JPEG, análisis, guardado y publicación MQTT. En `EVIDENCIAS_DIR` se escribe `metricas-auto-<sesión>.csv` aproximadamente cada 15 segundos y al detener Uvicorn con **Ctrl+C**. El CSV incluye los intentos fallidos y los cuadros que no generaron eventos. [Detalle de las mediciones](outputs/Flujo_API_placas.md#medición-en-modo-automático)

### Botones del panel y control en caliente

El panel tiene dos controles: **Iniciar/Detener automática** y **Audio servidor**. Ambos llaman a `POST /modo-automatico` (`{"activar": true|false}`) y `POST /audio-servidor` (`{"activado": true|false}`); el estado se lee de `GET /health`, que ahora incluye `audio_servidor`. No hace falta reiniciar la API para cambiarlos. El audio del servidor está **activado por defecto** (`PLACAS_AUDIO_SERVIDOR=1`); con `PLACAS_AUDIO_SERVIDOR=0` arranca apagado.

También se puede activar la automática sin variables de entorno con `POST /modo-automatico` y `{"activar": true, "camara_url": "http://192.168.1.20"}`. El firmware quedó en **SVGA 800×600 con `quality=40`** y exposición automática: con HD/q50 el ciclo mediano era 2.749 ms y con SVGA/q40 bajó a 0.923-1.979 ms según la sesión, conservando **60/60 exactas** en el corpus controlado (`work/barrido_camara_tiempo.py` y `work/validar_resolucion_ocr.py`). `PLACAS_CAMARA_TIMEOUT_S=8` evita que un JPEG colgado bloquee el bucle 30 s; los picos siguen existiendo y se descartan con reintento.

Para volver al arranque manual, detén Uvicorn, elimina `PLACAS_CAMARA_URL` con `Remove-Item Env:PLACAS_CAMARA_URL` en PowerShell o `unset PLACAS_CAMARA_URL` en Bash y vuelve a iniciar la API, o pulsa **Detener automática** en el panel.

## Comprobar el estado de la API

La ruta `GET /health` responde sin cargar modelos ni abrir conexiones nuevas:

```bash
curl http://127.0.0.1:8000/health
```

Devuelve `estado` (`ok` si el detector está cargado), `base`, `modelo`, `ocr`, `mqtt` y `camara_automatica`. El campo MQTT es informativo: la conexión es diferida y se establece al publicar la primera decisión. En `camara_automatica` se indican si el modo automático está `configurada`, si sigue `activo`, el `ultimo_fotograma` recibido, el `ultimo_error` (si el último intento falló) y el número de `fotogramas` analizados.

Antes de cargar los modelos, la API comprueba que `PLACAS_DB` exista y tenga la tabla `placas` con la columna `placa`. Si falta, el arranque se detiene con un mensaje que indica la ruta configurada en lugar de fallar en una consulta sin contexto.
