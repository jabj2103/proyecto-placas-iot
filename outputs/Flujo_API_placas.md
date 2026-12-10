# Flujo de la API de placas

En [`api_placas.py`](api_placas.py) se procesa cada foto con el motor OCR elegido al iniciar la API. Los comandos para usar la cámara y el panel están en el [README principal](../README.md).

## Cómo se procesa una captura

1. **Recepción del JPEG.** En captura manual, CameraWebServer envía la foto y su `captura_id` a `POST /capturas`. Con captura automática, la API solicita el JPEG a `GET /capture` de la cámara y genera un ID que comienza por `auto-`. Se validan el tipo de contenido, el tamaño del archivo y las dimensiones de la imagen.
2. **Detección de la placa.** Se ejecuta YOLO en CPU con un umbral de confianza de `0.25`. Se prueba primero un tamaño de entrada de `320` y, si no hay detecciones, se vuelve a intentar con `640` (`PLACAS_YOLO_ORDEN`, por defecto `320,640`). El A/B sobre las 60 capturas controladas dio 60/60 lecturas exactas con este orden frente a 57/60 con `640,320`, y menor tiempo medio de detección. Si aun así no hay cajas, un rescate busca candidatas a `960` con confianza `0.05` y forma de placa (ancho mínimo 70 px, alto mínimo 18 px en HD y aspecto 1,8-4,5); esas candidatas solo cuentan si el OCR lee un formato válido, para que un fondo con textura no bloquee el rearme automático. Como último recurso, un rescate por contorno busca rectángulos con forma de placa en la imagen completa (contornos amarillos HSV y, como respaldo, bordes genéricos); esas candidatas solo cuentan si el OCR produce una lectura firme. Con OpenCV se dibujan las cajas, se comprueba si corresponden a un mismo contorno y se recorta la placa cuando se identifica una sola.
3. **Lectura de los caracteres.** Con FastPlateOCR se usa el recorte YOLO en color, convertido de BGR a RGB. Se exige que la menor confianza de los caracteres leídos alcance `0.70`. Si el recorte directo no se acepta, se prueban recortes interiores del 10 %, 14 % y 18 % (sin borde, tornillos ni texto inferior) y se conserva la mejor lectura válida; la búsqueda se detiene cuando una lectura interior alcanza 0,90. Con Tesseract se usan recortes preprocesados. Si se activa la confirmación lateral, se corrige la perspectiva y se comprueba que la lectura coincida con la de EasyOCR.
4. **Consulta del registro.** Se validan formatos como `ABC123` y `ABC12D`. Si se acepta la lectura, se busca la matrícula por igualdad exacta en SQLite. La API devuelve `REGISTRADA` si la encuentra y `NO REGISTRADA` si no figura en la base. Si la detección o la lectura queda ambigua, devuelve `NO CONCLUYENTE` con el motivo.

## Qué se guarda y qué se envía al panel

En modo manual se guardan todas las capturas procesadas y la cámara recibe el resultado por HTTP. En modo automático se conservan en RAM las fotos mientras se analizan. Se guarda el JPEG del primer cuadro con lectura válida de cada matrícula durante un paso. Si hay una detección sin lectura válida, se puede guardar un único cuadro inconcluso para diagnóstico. Tres cuadros consecutivos sin detección marcan el final de un paso. Los cuadros sin detecciones se descartan.

Por cada evento guardado se escriben el JPEG original, las vistas intermedias disponibles y un `diagnostico.json`. La decisión y su referencia de evidencia se publican en `iot/final/placas/decisiones` con QoS 1. La API mantiene **una sola conexión MQTT** (`outputs/mqtt_placas.py`) y la reutiliza para todos los eventos, en lugar de abrir y cerrar una por captura. El evento incluye `origen` (`manual` o `automatico`) y el panel lo muestra como **Manual** u **Automática**. Si la decisión es `REGISTRADA`, `registrar_captura` anota también `movimiento` (`ingreso` o `salida`, alternando por placa en cada evento publicado) y `mensaje_audio` con el saludo según la hora. El computador de la API puede decir ese mensaje por el altavoz con una voz en español (`espeak-ng` o `spd-say`) si se activa `PLACAS_AUDIO_SERVIDOR=1`; el panel también puede decir el mismo texto con la voz del navegador tras pulsar **Activar audio**. Se recomienda usar una sola salida de audio para no oírlo duplicado. Node-RED muestra la decisión más reciente, el historial y las imágenes disponibles.

`GET /health` expone un chequeo ligero del detector, la base, el motor OCR, el estado MQTT y el estado del bucle automático. La API valida la base antes de cargar modelos y el bucle registra cualquier fallo y continúa: un error inesperado en una iteración no detiene la captura.

Desde el navegador local, la ruta `GET /evidencias/{carpeta}/foto` devuelve `detecciones.jpg` o el JPEG original. La ruta `GET /evidencias/{carpeta}/recorte` devuelve `recorte_yolo.png`.

Se mide `procesamiento_ms` desde que se recibe el JPEG completo hasta que se toma la decisión, antes de guardar la evidencia y publicar por MQTT. Dentro de ese tiempo se separan `deteccion_ms` (YOLO, incluido el segundo tamaño de entrada cuando hay cero cajas) y `lectura_ms` (recorte, OCR y consulta a SQLite). Con la captura guiada también se mide el tiempo de ida y vuelta, desde la solicitud de la foto hasta la recepción de la respuesta. El detalle de las pruebas está en [`resultados/`](../resultados/).

## Medición en modo automático

Al iniciar la API con `PLACAS_AUTO_METRICAS=1`, se escribe un CSV por sesión con una fila por intento de obtener un JPEG, incluidos los errores y los JPEG con marca de tiempo repetida. Los tiempos se expresan en milisegundos.

| Columna | Qué mide |
| --- | --- |
| `jpeg_ms` | Tiempo desde el inicio del intento hasta recibir el JPEG completo o recibir un error de la cámara. Incluye la espera por la ESP32-CAM y la transferencia por la red. El tiempo de espera del cliente HTTP se ajusta con `PLACAS_CAMARA_TIMEOUT_S` (por defecto 3 s). |
| `procesamiento_ms` | Tiempo de validación, detección, OCR y consulta a SQLite cuando corresponde, hasta que termina el análisis. |
| `deteccion_ms`, `lectura_ms` | Desglose de `procesamiento_ms`: inferencia de YOLO (con su eventual segunda escala) y tiempo desde el recorte hasta la lectura/consulta. Permiten ver si el costo está en detección o en OCR. |
| `guardado_ms`, `mqtt_ms` | Tiempo de escritura de la evidencia y de publicación al broker. Se completan cuando hay un evento que registrar. |
| `intervalo_intentos_ms`, `ciclo_ms` | Separación entre el inicio de dos intentos consecutivos y duración del intento actual hasta terminar su trabajo, respectivamente. El intervalo incluye la espera entre solicitudes. |
| `estado`, `cajas`, `detalle` | Distinguen fallos de la cámara (`error_camara`), del análisis (`error_analisis`), del registro (`error_registro`), JPEG repetidos y fotos analizadas. En las fotos analizadas se registra cuántas cajas encontró YOLO y el motivo de la decisión del cuadro. Un evento con `mqtt_ok=false` se guardó en disco pero no se publicó; el resumen lo cuenta como error. |

`captura_id` identifica el fotograma analizado. `evento_id` identifica la evidencia guardada y la publicación. Si se registra un inconcluso pendiente, puede corresponder a un fotograma anterior de esa misma sesión. Al cerrar la API se registra una fila adicional si quedó un inconcluso pendiente. Los promedios de consola para JPEG excluyen los intentos fallidos. El tiempo de MQTT termina en el broker. Para medir el tiempo hasta el panel, observa aparte la aparición de la lectura en la interfaz.
