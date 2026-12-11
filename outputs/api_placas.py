# Esta API se ejecuta en el computador. Recibe JPEG de la ESP32-CAM,
# localiza y lee la placa, consulta SQLite y publica la decisión para Node-RED.
import asyncio
import csv
import ipaddress
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import asynccontextmanager, closing
from datetime import datetime
from io import BytesIO
from itertools import combinations
from math import isfinite
from pathlib import Path
from statistics import mean
from threading import Lock, Thread
from time import perf_counter
from typing import Annotated, Literal
from uuid import uuid4

import cv2
import httpx
import numpy as np
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from huggingface_hub import hf_hub_download
from paho.mqtt import MQTTException
from PIL import Image, UnidentifiedImageError
from starlette.concurrency import run_in_threadpool
from ultralytics import YOLO

from mqtt_placas import PublicadorMQTT


# Mosquitto se alcanza desde la API por el puerto publicado en el computador.
MQTT_HOST = "127.0.0.1"
MQTT_PORT = 18884
TOPIC_DECISIONES = "iot/final/placas/decisiones"
publicador_mqtt = PublicadorMQTT(MQTT_HOST, MQTT_PORT, TOPIC_DECISIONES)
MAX_JPEG_BYTES = 5 * 1024 * 1024
MAX_JPEG_PIXELES = 12_000_000
# Cada etapa tiene su propio umbral. La confianza de YOLO corresponde a la caja
# y la de Tesseract a la lectura del texto.
UMBRAL_DETECTOR = 0.25
UMBRAL_OCR = 0.70
UMBRAL_FASTPLATE = 0.70
# Rescate para objetos pequeños lejanos: solo se intenta si las escalas
# normales no devuelven cajas. La caja debe superar filtros de forma y el
# OCR debe leer una matrícula válida; si no, el fotograma cuenta como vacío.
UMBRAL_RESCATE_DETECTOR = 0.05
TAMANO_RESCATE_YOLO = 960
# Rescate por contorno para placas pequeñas que YOLO deja bajo el umbral:
# solo se intenta si el rescate 960 no acepta ninguna candidata.
MAX_CANDIDATAS_CONTORNO = 3
AREA_MINIMA_CANDIDATA_CONTORNO = 0.0015
AREA_MAXIMA_CANDIDATA_CONTORNO = 0.15
CONTENCION_MINIMA_CAJAS = 0.90
COBERTURA_MINIMA_CONTORNO = 0.90
# El último carácter puede ser un dígito (ABC123) o una letra (ABC12D).
FORMATO_PLACA = re.compile(r"[A-Z]{3}[0-9]{2}[A-Z0-9]")
FORMATO_CON_SEPARADOR = re.compile(r"([A-Z]{3})[\s.\u00b7:\u2022-]*([0-9]{2}[A-Z0-9])")
UMBRAL_EASYOCR_LATERAL = 0.50
BRILLO_MINIMO_LATERAL_SIN_REALCE = 65
# Estas variables permiten usar una base de prueba y una carpeta por ensayo.
PLACAS_DB = Path(os.getenv(
    "PLACAS_DB", str(Path.home() / "Desktop" / "ProyectoPlacas" / "placas.db")
)).expanduser().resolve()
EVIDENCIAS_DIR = Path(os.getenv("EVIDENCIAS_DIR", str(PLACAS_DB.parent / "evidencias_api"))).expanduser().resolve()


def _banner_verdadero(valor: str) -> bool:
    return valor.strip().lower() in {"1", "true", "si", "sí", "yes"}


# El audio del computador queda activado por defecto. PLACAS_AUDIO_SERVIDOR=0
# lo desactiva desde el arranque y el panel puede cambiarlo en tiempo de ejecución.
AUDIO_SERVIDOR_ACTIVADO = _banner_verdadero(os.getenv("PLACAS_AUDIO_SERVIDOR", "1"))
_LOCK_CONFIG_AUDIO = Lock()


def audio_servidor_activado() -> bool:
    with _LOCK_CONFIG_AUDIO:
        return AUDIO_SERVIDOR_ACTIVADO


def fotogramas_rearme_desde_entorno() -> int:
    valor = os.getenv("PLACAS_AUTO_REARME_FOTOGRAMAS", "3").strip()
    try:
        cantidad = int(valor)
    except ValueError as error:
        raise RuntimeError(
            "PLACAS_AUTO_REARME_FOTOGRAMAS debe ser un entero de fotogramas vacíos, por ejemplo 2."
        ) from error
    if cantidad < 1:
        raise RuntimeError("PLACAS_AUTO_REARME_FOTOGRAMAS debe ser al menos 1.")
    return cantidad


FOTOGRAMAS_VACIOS_PARA_REARMAR = fotogramas_rearme_desde_entorno()
ESPERA_EVIDENCIA_INCONCLUSA_S = 2.0
CAMARA_TIMEOUT_S = float(os.getenv("PLACAS_CAMARA_TIMEOUT_S", "3.0"))


def escalas_yolo_desde_entorno() -> tuple[int, ...]:
    valor = os.getenv("PLACAS_YOLO_ORDEN", "320,640")
    try:
        escalas = tuple(int(parte.strip()) for parte in valor.split(","))
    except ValueError as error:
        raise RuntimeError(
            "PLACAS_YOLO_ORDEN debe ser una lista de tamaños separados por coma, por ejemplo 320,640."
        ) from error
    if not escalas or any(tamano <= 0 for tamano in escalas):
        raise RuntimeError("PLACAS_YOLO_ORDEN debe contener tamaños positivos.")
    return escalas
COLUMNAS_METRICAS_AUTO = (
    "hora_inicio", "intento", "intervalo_intentos_ms", "estado", "captura_id", "jpeg_ms", "jpeg_bytes",
    "ancho", "alto", "procesamiento_ms", "deteccion_ms", "lectura_ms", "cajas", "decision", "detalle",
    "evento_id", "guardado_ms",
    "evidencia_completa", "mqtt_ms", "mqtt_ok", "ciclo_ms",
)

logger = logging.getLogger(__name__)
logger_auto = logging.getLogger("uvicorn.error.placas.auto")
# Las peticiones comparten los modelos cargados al iniciar el servidor.
bloqueo_detector = Lock()
bloqueo_easyocr = Lock()


class DiagnosticoCaptura:
    # Reúne la evidencia de una petición para poder inspeccionar cada etapa después.
    def __init__(self):
        self.original: bytearray | None = None
        self.imagenes: dict[str, np.ndarray] = {}
        self.entradas_ocr: dict[str, bytes] = {}
        self.detecciones: list[dict] = []
        self.lecturas_ocr: dict[str, list[tuple[str, float]]] = {}
        self.resolucion: dict | None = None
        self.recorte_xyxy: list[int] | None = None
        self.cajas_agrupadas = 0
        self.esquinas_placa_xy: list[list[float]] | None = None
        self.rescate_lateral: dict | None = None

    def guardar(self, captura_id: str, decision: dict) -> dict:
        carpeta = None
        try:
            EVIDENCIAS_DIR.mkdir(parents=True, exist_ok=True)
            # El sufijo aleatorio evita sobrescribir evidencia si se reintenta el mismo ID.
            carpeta = Path(tempfile.mkdtemp(prefix=f"{captura_id}-", dir=EVIDENCIAS_DIR))
            (carpeta / "original.jpg").write_bytes(self.original)
            for nombre, imagen in self.imagenes.items():
                if nombre == "recorte_yolo.png" and imagen.shape[1] < 640:
                    # Vista ampliada para el panel: el OCR ya usó el recorte original.
                    imagen = _mejorar_para_ocr(imagen)
                codificada, buffer = cv2.imencode(Path(nombre).suffix, imagen)
                if not codificada:
                    raise OSError(f"No se pudo codificar {nombre}.")
                (carpeta / nombre).write_bytes(buffer.tobytes())
            for nombre, contenido in self.entradas_ocr.items():
                (carpeta / nombre).write_bytes(contenido)
            datos = {
                **decision,
                "umbral_detector": UMBRAL_DETECTOR,
                "umbral_ocr": UMBRAL_OCR,
                "resolucion_original": self.resolucion,
                "detecciones": self.detecciones,
                "recorte_xyxy": self.recorte_xyxy,
                "cajas_agrupadas": self.cajas_agrupadas,
                "esquinas_placa_xy": self.esquinas_placa_xy,
                "lecturas_ocr": self.lecturas_ocr,
            }
            if self.rescate_lateral is not None:
                datos["rescate_lateral"] = self.rescate_lateral
            (carpeta / "diagnostico.json").write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, cv2.error) as error:
            logger.warning("No se pudo guardar toda la evidencia de %s: %s", captura_id, error)
            return {"carpeta": carpeta.name if carpeta else None, "completa": False}
        return {"carpeta": carpeta.name, "completa": True}


class PasoAutomatico:
    """Selecciona la evidencia que se guarda durante un paso por la cámara."""

    def __init__(self):
        self.placas = set()
        self.vacios_seguidos = 0
        self.pendiente: tuple[dict, DiagnosticoCaptura] | None = None
        self.inicio_lectura = 0.0
        self.inconclusa_guardada = False

    def tomar_inconclusa(self):
        evidencia, self.pendiente = self.pendiente, None
        self.inconclusa_guardada = evidencia is not None
        return evidencia

    def observar(self, decision: dict, diagnostico: DiagnosticoCaptura):
        if not diagnostico.detecciones[-1]["cajas"]:
            self.vacios_seguidos += 1
            if self.vacios_seguidos == FOTOGRAMAS_VACIOS_PARA_REARMAR:
                self.placas.clear()
                evidencia = self.tomar_inconclusa()
                self.inconclusa_guardada = False
                return evidencia
            return None

        self.vacios_seguidos = 0
        if decision["decision"] != "NO CONCLUYENTE":
            placa = decision["placa"]
            self.pendiente = None
            if placa in self.placas:
                return None
            self.placas.add(placa)
            return decision, diagnostico

        if self.placas or self.inconclusa_guardada:
            return None
        ahora = perf_counter()
        if self.pendiente is None:
            self.pendiente = decision, diagnostico
            self.inicio_lectura = ahora
        elif (decision["confianza_detector"] or 0) > (self.pendiente[0]["confianza_detector"] or 0):
            self.pendiente = decision, diagnostico
        if ahora - self.inicio_lectura >= ESPERA_EVIDENCIA_INCONCLUSA_S:
            return self.tomar_inconclusa()
        return None


def ejecutar_tesseract(ejecutable: str, argumentos: list[str], imagen: bytes | None = None) -> str:
    # Envía la imagen al ejecutable por stdin y recupera el texto desde stdout.
    proceso = subprocess.run(
        [ejecutable, *argumentos],
        input=imagen,
        capture_output=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proceso.returncode:
        detalle = proceso.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Tesseract devolvió un error: {detalle}")
    return proceso.stdout.decode("utf-8-sig")


def abrir_bd():
    # La consulta de una placa abre SQLite en modo de solo lectura.
    return sqlite3.connect(f"{PLACAS_DB.as_uri()}?mode=ro", uri=True)


def verificar_base() -> None:
    # Comprueba la base antes de cargar modelos para fallar con un mensaje claro.
    if not PLACAS_DB.is_file():
        raise RuntimeError(
            f"No se encontró la base de placas en {PLACAS_DB}. Configura PLACAS_DB con la ruta a placas.db."
        )
    try:
        with closing(abrir_bd()) as bd:
            columnas = {fila[1] for fila in bd.execute("PRAGMA table_info(placas)")}
            if "placa" not in columnas:
                raise RuntimeError(f"La base {PLACAS_DB} no tiene la tabla placas con la columna placa.")
            bd.execute("SELECT placa FROM placas LIMIT 1").fetchone()
    except sqlite3.Error as error:
        raise RuntimeError(f"No se pudo leer la base de placas {PLACAS_DB}: {error}") from error


def preparar_tesseract() -> str:
    ruta_windows = Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR" / "tesseract.exe"
    tesseract = os.getenv("TESSERACT_EXE") or shutil.which("tesseract")
    if not tesseract and ruta_windows.is_file():
        tesseract = str(ruta_windows)
    if not tesseract:
        raise RuntimeError("Instala Tesseract o indica su ejecutable con TESSERACT_EXE.")
    idiomas = ejecutar_tesseract(tesseract, ["--list-langs"])
    if "eng" not in idiomas.splitlines():
        raise RuntimeError("Falta el idioma eng en la instalación de Tesseract.")
    return tesseract


def preparar_fastplate():
    # Se cargan los mismos pesos ONNX y la configuración RGB usados en las pruebas.
    try:
        from fast_plate_ocr import LicensePlateRecognizer
    except ImportError as error:
        raise RuntimeError('Instala fast-plate-ocr[onnx]==1.1.0 en el entorno de la API.') from error

    carpeta_predeterminada = Path(__file__).resolve().parent / "modelos" / "fastplate"
    carpeta = Path(os.getenv("PLACAS_FASTPLATE_DIR", str(carpeta_predeterminada))).expanduser()
    pesos = carpeta / "cct_s_v2_global.onnx"
    configuracion = carpeta / "cct_s_v2_global_plate_config.yaml"
    if not pesos.is_file() or not configuracion.is_file():
        raise RuntimeError(f"Faltan los archivos de cct-s-v2-global-model en {carpeta}. Revisa PLACAS_FASTPLATE_DIR.")
    return LicensePlateRecognizer(
        onnx_model_path=pesos, plate_config_path=configuracion, providers=["CPUExecutionProvider"],
    )


def validar_url_camara(camara: str) -> httpx.URL:
    url = httpx.URL(camara.strip())
    if url.scheme != "http" or not url.host or url.userinfo or url.path != "/" or url.query or url.fragment:
        raise RuntimeError(
            "Usa la URL base de CameraWebServer, por ejemplo http://192.168.1.65 (sin /capture ni parámetros)."
        )
    return url


def intervalo_automatico_desde_entorno() -> float:
    intervalo = float(os.getenv("PLACAS_AUTO_INTERVALO_S", "0.5"))
    if not isfinite(intervalo) or intervalo <= 0:
        raise RuntimeError("PLACAS_AUTO_INTERVALO_S debe ser un número de segundos mayor que cero.")
    return intervalo


async def iniciar_captura_automatica(app: FastAPI, url: httpx.URL, intervalo: float) -> None:
    if app.state.estado_auto["activo"]:
        raise RuntimeError("La captura automática ya está activa.")
    if not isfinite(CAMARA_TIMEOUT_S) or CAMARA_TIMEOUT_S <= 0:
        raise RuntimeError("PLACAS_CAMARA_TIMEOUT_S debe ser mayor que cero.")
    detener = asyncio.Event()
    tarea = asyncio.create_task(
        capturar_automaticamente(app, url.copy_with(path="/capture"), intervalo, detener)
    )
    app.state.auto_control = {"detener": detener, "tarea": tarea}
    app.state.estado_auto.update(configurada=True, activo=True, ultimo_error=None)
    logger_auto.info("Captura automática activada para %s.", url)


async def detener_captura_automatica(app: FastAPI) -> None:
    control = getattr(app.state, "auto_control", None)
    if control is None:
        app.state.estado_auto["activo"] = False
        return
    control["detener"].set()
    try:
        await asyncio.wait_for(control["tarea"], timeout=15)
    except TimeoutError:
        logger_auto.warning("La captura automática tardó más de 15 s en cerrarse; se cancela.")
        control["tarea"].cancel()
        try:
            await control["tarea"]
        except (asyncio.CancelledError, Exception):
            pass
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger_auto.error("Error al cerrar la captura automática: %s", error)
    finally:
        app.state.estado_auto["activo"] = False
        app.state.auto_control = None
        logger_auto.info("Captura automática desactivada.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # El motor se selecciona una vez al arrancar y se carga solo el necesario.
    motor = os.getenv("PLACAS_OCR_MOTOR", "tesseract").strip().lower()
    if motor not in {"tesseract", "fastplate"}:
        raise RuntimeError("PLACAS_OCR_MOTOR debe ser tesseract o fastplate.")
    app.state.escalas_yolo = escalas_yolo_desde_entorno()
    app.state.tesseract = preparar_tesseract() if motor == "tesseract" else None
    app.state.fastplate = preparar_fastplate() if motor == "fastplate" else None

    verificar_base()
    pesos = hf_hub_download(
        repo_id="Koushim/yolov8-license-plate-detection",
        filename="best.pt",
        local_files_only=True,
    )
    app.state.detector = YOLO(pesos)
    app.state.lector_lateral = None
    # El segundo lector solo se carga al habilitar la confirmación para vistas laterales.
    if motor == "tesseract" and os.getenv("PLACAS_OCR_LATERAL") == "1":
        try:
            from easyocr import Reader

            app.state.lector_lateral = Reader(["en"], gpu=False, detector=False, download_enabled=False, verbose=False)
        except (ImportError, OSError, RuntimeError) as error:
            raise RuntimeError("PLACAS_OCR_LATERAL requiere EasyOCR y sus pesos en inglés instalados.") from error
        logger.info("Verificación lateral con Tesseract y EasyOCR habilitada.")
    app.state.estado_auto = {
        "configurada": False,
        "activo": False,
        "ultimo_fotograma": None,
        "ultimo_error": None,
        "fotogramas": 0,
    }
    app.state.auto_control = None
    camara = os.getenv("PLACAS_CAMARA_URL", "").strip()
    try:
        if camara:
            url = validar_url_camara(camara)
            await iniciar_captura_automatica(app, url, intervalo_automatico_desde_entorno())
        yield
    finally:
        await detener_captura_automatica(app)
        publicador_mqtt.cerrar()


def _origenes_permitidos() -> list[str]:
    # Orígenes del panel para CORS. PLACAS_CORS_ORIGENES (separados por comas)
    # permite sumar el acceso desde el teléfono por LAN/Tailscale sin tocar código.
    origenes = [
        "http://127.0.0.1:1880",
        "http://localhost:1880",
        "http://192.168.1.23:1880",
    ]
    origenes.extend(
        origen.strip()
        for origen in os.getenv("PLACAS_CORS_ORIGENES", "").split(",")
        if origen.strip()
    )
    return origenes


app = FastAPI(title="Reconocimiento de placas", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origenes_permitidos(),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.get("/health")
def ver_salud(request: Request) -> dict:
    # Chequeo ligero: no carga modelos ni abre conexiones nuevas.
    detector = getattr(request.app.state, "detector", None)
    motor = "fastplate" if getattr(request.app.state, "fastplate", None) is not None else "tesseract"
    return {
        "estado": "ok" if detector is not None else "degradado",
        "base": "ok",
        "modelo": "ok" if detector is not None else "no cargado",
        "ocr": motor,
        "mqtt": "conectado" if publicador_mqtt.esta_conectado() else "sin conexion",
        "audio_servidor": audio_servidor_activado(),
        "camara_automatica": getattr(request.app.state, "estado_auto", {}),
    }


@app.post("/modo-automatico")
async def controlar_modo_automatico(request: Request, cuerpo: dict) -> dict:
    """Activa o desactiva la captura automática sin reiniciar la API."""
    activar = cuerpo.get("activar")
    if not isinstance(activar, bool):
        raise HTTPException(400, 'Envía {"activar": true} o {"activar": false}.')
    if activar:
        camara = str(cuerpo.get("camara_url") or os.getenv("PLACAS_CAMARA_URL", "")).strip()
        if not camara:
            raise HTTPException(400, "Falta camara_url para activar la captura automática.")
        try:
            url = validar_url_camara(camara)
            intervalo = float(cuerpo.get("intervalo_s", intervalo_automatico_desde_entorno()))
            if not isfinite(intervalo) or intervalo <= 0:
                raise ValueError("intervalo_s debe ser mayor que cero.")
            await iniciar_captura_automatica(request.app, url, intervalo)
        except (RuntimeError, ValueError, TypeError) as error:
            raise HTTPException(400, str(error)) from error
    else:
        await detener_captura_automatica(request.app)
    return {
        "configurada": request.app.state.estado_auto["configurada"],
        "activo": request.app.state.estado_auto["activo"],
    }


@app.post("/audio-servidor")
def controlar_audio_servidor(cuerpo: dict) -> dict:
    """Activa o desactiva la voz del computador sin reiniciar la API."""
    global AUDIO_SERVIDOR_ACTIVADO
    activado = cuerpo.get("activado")
    if not isinstance(activado, bool):
        raise HTTPException(400, 'Envía {"activado": true} o {"activado": false}.')
    with _LOCK_CONFIG_AUDIO:
        AUDIO_SERVIDOR_ACTIVADO = activado
    return {"audio_servidor": activado}


def _cliente_es_local(host: str) -> bool:
    # Solo redes locales: loopback, LAN privada o el rango CGNAT de Tailscale
    # (100.64.0.0/10), que `is_private` no marca como privado en Python 3.12.
    try:
        direccion = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        direccion.is_loopback
        or direccion.is_private
        or direccion in ipaddress.ip_network("100.64.0.0/10")
    )


@app.get("/evidencias/{carpeta}/{vista}", response_class=FileResponse)
def ver_evidencia(request: Request, carpeta: str, vista: Literal["foto", "recorte"]) -> FileResponse:
    # El panel pide una de las dos vistas; se sirve solo a clientes locales
    # (el mismo computador, la LAN de casa o Tailscale desde el teléfono).
    # Se aceptan nombres de carpeta válidos y los archivos previstos dentro de ella.
    if (
        request.client is None
        or not _cliente_es_local(request.client.host)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,73}", carpeta)
    ):
        raise HTTPException(404, "Imagen no disponible.")

    directorio = EVIDENCIAS_DIR / carpeta
    if directorio.resolve() != directorio:
        raise HTTPException(404, "Imagen no disponible.")

    # La foto anotada es la primera opción. Si falta, se muestra el JPEG original.
    nombres = ("detecciones.jpg", "original.jpg") if vista == "foto" else ("recorte_yolo.png",)
    for nombre in nombres:
        archivo = directorio / nombre
        if archivo.is_file() and archivo.resolve() == archivo:
            tipo = "image/jpeg" if archivo.suffix == ".jpg" else "image/png"
            return FileResponse(archivo, media_type=tipo, headers={"Cache-Control": "private, no-store"})

    raise HTTPException(404, "Imagen no disponible.")


@app.get("/anuncios/{captura_id}", response_class=FileResponse)
def ver_anuncio(request: Request, captura_id: str) -> FileResponse:
    # WAV del anuncio del evento, para el panel del teléfono. Mientras la
    # síntesis está en curso responde 404 y el panel reintenta unos segundos.
    if (
        request.client is None
        or not _cliente_es_local(request.client.host)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", captura_id)
    ):
        raise HTTPException(404, "Audio no disponible.")
    archivo = _ruta_anuncio(captura_id)
    if not archivo.is_file():
        raise HTTPException(404, "Audio no disponible.")
    return FileResponse(archivo, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})


def validar_jpeg(contenido: bytearray) -> None:
    # Verifica el formato y el tamaño descomprimido antes de usar OpenCV y YOLO.
    if not contenido.startswith(b"\xff\xd8\xff"):
        raise HTTPException(400, "El cuerpo debe contener un JPEG válido.")
    try:
        with Image.open(BytesIO(contenido), formats=["JPEG"]) as imagen:
            if imagen.width * imagen.height > MAX_JPEG_PIXELES:
                raise HTTPException(413, "La imagen supera los 12 megapíxeles.")
            imagen.load()
    except Image.DecompressionBombError as error:
        raise HTTPException(413, "La imagen supera los 12 megapíxeles.") from error
    except (UnidentifiedImageError, OSError) as error:
        raise HTTPException(400, "El cuerpo debe contener un JPEG válido.") from error


def leer_lineas(
    tesseract: str, imagen: np.ndarray, psm: int, diagnostico: DiagnosticoCaptura, variante: str,
    restringir_caracteres: bool = True,
) -> list[tuple[str, float]]:
    _, png = cv2.imencode(".png", imagen)
    contenido = png.tobytes()
    diagnostico.entradas_ocr[f"ocr_{variante}.png"] = contenido
    argumentos = ["stdin", "stdout", "-l", "eng", "--oem", "1", "--psm", str(psm)]
    if restringir_caracteres:
        argumentos.extend(["-c", "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-"])
    salida = ejecutar_tesseract(tesseract, [*argumentos, "tsv"], contenido)

    # El TSV trae las palabras y su confianza. Para cada línea se conserva el mínimo.
    palabras_por_linea = {}
    for fila in csv.DictReader(salida.splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE):
        texto = fila["text"].strip()
        if fila["level"] == "5" and texto:
            clave = (fila["page_num"], fila["block_num"], fila["par_num"], fila["line_num"])
            palabras_por_linea.setdefault(clave, []).append((texto, float(fila["conf"]) / 100))

    lineas = [
        (" ".join(texto for texto, _ in palabras), min(conf for _, conf in palabras))
        for palabras in palabras_por_linea.values()
    ]
    diagnostico.lecturas_ocr[variante] = lineas
    return lineas


def contornos_amarillos(recorte: np.ndarray, brillo_minimo: int = 90):
    # La máscara HSV separa el fondo amarillo para buscar el borde de la placa.
    hsv = cv2.cvtColor(recorte, cv2.COLOR_BGR2HSV)
    mascara = cv2.inRange(hsv, (12, 80, brillo_minimo), (42, 255, 255))
    contornos, _ = cv2.findContours(mascara, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return contornos


def esquinas_contorno(contorno: np.ndarray) -> np.ndarray | None:
    perimetro = cv2.arcLength(contorno, True)
    for tolerancia in (0.012, 0.025, 0.035):
        vertices = cv2.approxPolyDP(contorno, tolerancia * perimetro, True).reshape(-1, 2)
        if len(vertices) == 4:
            break
    else:
        return None

    sumas = vertices.sum(axis=1)
    diferencias = vertices[:, 1] - vertices[:, 0]
    # Orden de las esquinas para proyectarlas en el mismo orden sobre el rectángulo.
    orden = [sumas.argmin(), diferencias.argmin(), sumas.argmax(), diferencias.argmax()]
    if len(set(orden)) != 4:
        return None
    return vertices[orden].astype(np.float32)


def buscar_esquinas_placa(recorte: np.ndarray, brillo_minimo: int = 90) -> np.ndarray | None:
    # Solo se usa una geometría si aparece un contorno único con proporciones de placa.
    posibles = []
    for contorno in contornos_amarillos(recorte, brillo_minimo):
        envolvente = cv2.convexHull(contorno)
        _, _, ancho, alto = cv2.boundingRect(envolvente)
        if ancho < 32 or alto < 16 or not 1.25 <= ancho / alto <= 3.5:
            continue
        area = cv2.contourArea(envolvente)
        if area < 0.65 * ancho * alto or cv2.contourArea(contorno) < 0.72 * area:
            continue
        esquinas = esquinas_contorno(envolvente)
        if esquinas is not None:
            posibles.append(esquinas)
    if len(posibles) != 1 or cv2.contourArea(posibles[0]) < 0.15 * recorte.shape[0] * recorte.shape[1]:
        return None
    return posibles[0]


def _iou_cajas(primera, segunda) -> float:
    x1, y1 = max(primera[0], segunda[0]), max(primera[1], segunda[1])
    x2, y2 = min(primera[2], segunda[2]), min(primera[3], segunda[3])
    cruce = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    area = (primera[2] - primera[0]) * (primera[3] - primera[1])
    area += (segunda[2] - segunda[0]) * (segunda[3] - segunda[1])
    return cruce / (area - cruce) if area > cruce else 0.0


def buscar_candidatas_contorno(imagen: np.ndarray) -> list[dict]:
    # Busca rectángulos con forma de placa en el cuadro completo. Primero
    # el contorno amarillo ya usado en los recortes y, como respaldo, los
    # contornos de bordes. La prioridad favorece cuadriláteros completos,
    # alejados del borde de la imagen y con mayor área.
    alto, ancho = imagen.shape[:2]
    area_imagen = ancho * alto
    ancho_minimo = max(40.0, ancho * 0.045)
    alto_minimo = max(12.0, alto * 0.02)
    candidatas: list[tuple[tuple[int, int, float], dict]] = []

    def registrar(caja: list[float], area_contorno: float, clase: int, esquinas) -> None:
        x, y, x2, y2 = caja
        toca_borde = x <= 2 or y <= 2 or x2 >= ancho - 2 or y2 >= alto - 2
        prioridad = (clase + (0 if esquinas is not None else 1), int(toca_borde), -area_contorno)
        candidatas.append((prioridad, {"xyxy": [float(v) for v in caja], "confianza": 0.0}))

    for orden_brillo, brillo in enumerate((90, 65)):
        for contorno in contornos_amarillos(imagen, brillo):
            envolvente = cv2.convexHull(contorno)
            x, y, w, h = cv2.boundingRect(envolvente)
            area = cv2.contourArea(envolvente)
            if w < ancho_minimo or h < alto_minimo or not 1.8 <= w / h <= 4.5:
                continue
            if not AREA_MINIMA_CANDIDATA_CONTORNO * area_imagen <= area <= AREA_MAXIMA_CANDIDATA_CONTORNO * area_imagen:
                continue
            if area < 0.62 * w * h:
                continue
            registrar([x, y, x + w, y + h], area, orden_brillo * 2, esquinas_contorno(envolvente))

    gris = cv2.GaussianBlur(cv2.cvtColor(imagen, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    bordes = cv2.Canny(gris, 50, 150)
    bordes = cv2.morphologyEx(bordes, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=1)
    contornos, _ = cv2.findContours(bordes, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contorno in contornos:
        area = cv2.contourArea(contorno)
        if not AREA_MINIMA_CANDIDATA_CONTORNO * area_imagen <= area <= AREA_MAXIMA_CANDIDATA_CONTORNO * area_imagen:
            continue
        x, y, w, h = cv2.boundingRect(contorno)
        if w < ancho_minimo or h < alto_minimo or not 1.8 <= w / h <= 4.5:
            continue
        if area < 0.55 * w * h:
            continue
        registrar([x, y, x + w, y + h], area, 4, esquinas_contorno(cv2.convexHull(contorno)))

    candidatas.sort(key=lambda item: item[0])
    seleccionadas: list[dict] = []
    for _, caja in candidatas:
        if any(_iou_cajas(caja["xyxy"], otra["xyxy"]) > 0.45 for otra in seleccionadas):
            continue
        seleccionadas.append(caja)
        if len(seleccionadas) >= MAX_CANDIDATAS_CONTORNO:
            break
    return seleccionadas


def rectificar_placa(recorte: np.ndarray, esquinas: np.ndarray, ancho: int, alto: int) -> np.ndarray:
    # Convierte la vista inclinada en una vista frontal aproximada para el OCR.
    # INTER_CUBIC evita el aspecto borroso de la interpolación lineal al ampliar.
    destino = np.float32([[0, 0], [ancho - 1, 0], [ancho - 1, alto - 1], [0, alto - 1]])
    matriz = cv2.getPerspectiveTransform(esquinas, destino)
    return cv2.warpPerspective(recorte, matriz, (ancho, alto), flags=cv2.INTER_CUBIC)


def _mejorar_para_ocr(imagen: np.ndarray) -> np.ndarray:
    # Amplía recortes pequeños con Lanczos y aplica un realce moderado (unsharp).
    # No crea detalle nuevo: sirve como respaldo cuando el recorte llega muy
    # pequeño a FastPlateOCR y como vista ampliada del panel.
    alto, ancho = imagen.shape[:2]
    if 0 < ancho < 640:
        imagen = cv2.resize(
            imagen, (640, max(1, round(alto * 640 / ancho))), interpolation=cv2.INTER_LANCZOS4,
        )
    desenfoque = cv2.GaussianBlur(imagen, (0, 0), 3)
    return np.clip(cv2.addWeighted(imagen, 1.7, desenfoque, -0.7, 0), 0, 255).astype(np.uint8)


def aislar_linea_amarilla(recorte: np.ndarray) -> np.ndarray | None:
    # Intenta aislar seis componentes de tamaño compatible con los caracteres.
    contornos = contornos_amarillos(recorte)
    if not contornos:
        return None
    contorno = cv2.convexHull(max(contornos, key=cv2.contourArea))
    _, _, ancho, alto = cv2.boundingRect(contorno)
    if not 1.4 <= ancho / alto <= 3.5 or cv2.contourArea(contorno) < recorte.shape[0] * recorte.shape[1] * 0.25:
        return None
    esquinas = esquinas_contorno(contorno)
    if esquinas is None:
        return None
    rectificada = rectificar_placa(recorte, esquinas, ancho, alto)

    gris = cv2.cvtColor(rectificada, cv2.COLOR_BGR2GRAY)
    _, binaria = cv2.threshold(gris, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    _, etiquetas, regiones, _ = cv2.connectedComponentsWithStats(binaria)
    componentes = [
        i for i, (x, y, w, h, area) in enumerate(regiones[1:], 1)
        if 0.26 * alto < h < 0.87 * alto and 0.027 * ancho < w < 0.24 * ancho
        and 0 < x < x + w < ancho and 0 < y < y + h < alto and area > 0.1 * w * h
    ]
    if len(componentes) != 6:
        return None
    mascara_texto = np.isin(etiquetas, componentes)
    filas, columnas = np.where(mascara_texto)
    linea = mascara_texto[filas.min():filas.max() + 1, columnas.min():columnas.max() + 1]
    return np.where(linea, 0, 255).astype(np.uint8)


def reconocer_linea_amarilla(
    tesseract: str, recorte: np.ndarray, diagnostico: DiagnosticoCaptura,
) -> dict[str, float]:
    linea = aislar_linea_amarilla(recorte)
    if linea is None:
        return {}

    # La segunda lectura comprueba que el texto se mantenga al cambiar la escala.
    borde = cv2.copyMakeBorder(linea, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=255)
    imagenes = {}
    for alto in (100, 200):
        ancho = round(borde.shape[1] * alto / borde.shape[0])
        imagenes[alto] = cv2.resize(borde, (ancho, alto), interpolation=cv2.INTER_AREA)

    candidatas = {}
    # PSM 8 relee la matrícula como una palabra cuando la línea no se confirma.
    for psm in (7, 8):
        lecturas = []
        for alto, imagen in imagenes.items():
            variante = f"linea_amarilla_{alto}" if psm == 7 else f"linea_amarilla_palabra_{alto}"
            filas = leer_lineas(tesseract, imagen, psm, diagnostico, variante, restringir_caracteres=False)
            if len(filas) != 1:
                break
            texto, confianza = filas[0]
            lecturas.append((re.sub(r"[\s-]+", "", texto), confianza))

        if len(lecturas) != 2:
            continue
        (primera, confianza_primera), (segunda, confianza_segunda) = lecturas
        if primera == segunda and FORMATO_PLACA.fullmatch(primera):
            confianza = min(confianza_primera, confianza_segunda)
            candidatas[primera] = max(candidatas.get(primera, 0.0), confianza)
            if confianza >= UMBRAL_OCR:
                break
    return candidatas


def leer_franja_rectificada(
    tesseract: str, gris: np.ndarray, diagnostico: DiagnosticoCaptura, variante: str,
) -> tuple[str, float] | None:
    alto, ancho = gris.shape
    _, binaria = cv2.threshold(gris, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    # Excluye el borde y la línea inferior donde aparece el municipio.
    franja = binaria[round(alto * 0.05):round(alto * 0.767), round(ancho * 0.025):round(ancho * 0.975)]
    entrada = cv2.copyMakeBorder(franja, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=255)
    filas = leer_lineas(tesseract, entrada, 7, diagnostico, variante, restringir_caracteres=False)
    if len(filas) != 1:
        return None
    texto, confianza = filas[0]
    return re.sub(r"[\s-]+", "", texto), confianza


def reconocer_placa_rectificada(
    tesseract: str, recorte: np.ndarray, esquinas: np.ndarray, diagnostico: DiagnosticoCaptura,
) -> dict[str, float]:
    # Dos tamaños de una misma vista rectificada deben producir la misma matrícula.
    imagenes = []
    lecturas = []
    for ancho in (384, 640):
        rectificada = rectificar_placa(recorte, esquinas, ancho, ancho // 2)
        gris = cv2.cvtColor(rectificada, cv2.COLOR_BGR2GRAY)
        lectura = leer_franja_rectificada(tesseract, gris, diagnostico, f"rectificada_{ancho}")
        if lectura is None:
            return {}
        imagenes.append(gris)
        lecturas.append(lectura)

    (primera, confianza_primera), (segunda, confianza_segunda) = lecturas
    if primera != segunda or not FORMATO_PLACA.fullmatch(primera):
        return {}

    menor = min(confianza_primera, confianza_segunda)
    mayor = max(confianza_primera, confianza_segunda)
    if menor < UMBRAL_OCR <= mayor:
        # Reintenta solo la escala que quedó por debajo del umbral.
        debil = imagenes[0] if confianza_primera < confianza_segunda else imagenes[1]
        suavizada = cv2.GaussianBlur(debil, (5, 5), 0)
        reintento = leer_franja_rectificada(
            tesseract, suavizada, diagnostico, f"rectificada_{debil.shape[1]}_suavizada",
        )
        if reintento is not None and reintento[0] == primera:
            menor = min(mayor, max(menor, reintento[1]))
    return {primera: menor}


def reconocer_placa(
    tesseract: str, recorte: np.ndarray, diagnostico: DiagnosticoCaptura, esquinas: np.ndarray | None,
) -> dict[str, float]:
    # Empieza con el recorte completo en gris, ampliado y binarizado.
    gris = cv2.cvtColor(recorte, cv2.COLOR_BGR2GRAY)
    escalado = cv2.resize(gris, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    _, binaria = cv2.threshold(escalado, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    borde = cv2.copyMakeBorder(binaria, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=255)
    lecturas = leer_lineas(tesseract, borde, 6, diagnostico, "completo")
    if not any(
        FORMATO_PLACA.fullmatch(re.sub(r"[\s-]+", "", texto)) and conf >= UMBRAL_OCR
        for texto, conf in lecturas
    ):
        # En placas de dos líneas, el municipio suele ocupar la franja inferior.
        superior = binaria[:round(binaria.shape[0] * 0.80)]
        superior = cv2.copyMakeBorder(superior, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=255)
        lecturas = lecturas + leer_lineas(tesseract, superior, 7, diagnostico, "franja_superior")

    candidatas = {}
    for texto, confianza in lecturas:
        placa = re.sub(r"[\s-]+", "", texto)
        if FORMATO_PLACA.fullmatch(placa):
            candidatas[placa] = max(candidatas.get(placa, 0.0), confianza)
    if not any(confianza >= UMBRAL_OCR for confianza in candidatas.values()):
        for placa, confianza in reconocer_linea_amarilla(tesseract, recorte, diagnostico).items():
            candidatas[placa] = max(candidatas.get(placa, 0.0), confianza)
    if esquinas is not None and not any(confianza >= UMBRAL_OCR for confianza in candidatas.values()):
        for placa, confianza in reconocer_placa_rectificada(tesseract, recorte, esquinas, diagnostico).items():
            candidatas[placa] = max(candidatas.get(placa, 0.0), confianza)
    return candidatas


def limites_recorte(caja, ancho: int, alto: int) -> list[int]:
    x1, y1, x2, y2 = map(int, caja)
    return [max(0, x1 - 5), max(0, y1 - 5), min(ancho, x2 + 5), min(alto, y2 + 5)]


def contencion_cajas(primera, segunda) -> float:
    # Mide cuánto de la caja menor queda cubierto por la otra detección.
    x1, y1, x2, y2 = primera
    a1, b1, a2, b2 = segunda
    cruce_x = max(0, min(x2, a2) - max(x1, a1))
    cruce_y = max(0, min(y2, b2) - max(y1, b1))
    area_menor = min((x2 - x1) * (y2 - y1), (a2 - a1) * (b2 - b1))
    return cruce_x * cruce_y / area_menor if area_menor > 0 else 0.0


def buscar_placa_compartida(imagen: np.ndarray, cajas: list[list[float]]) -> np.ndarray | None:
    # Agrupa cajas muy solapadas si un mismo contorno amarillo es compatible con todas.
    if any(contencion_cajas(a, b) < CONTENCION_MINIMA_CAJAS for a, b in combinations(cajas, 2)):
        return None

    alto, ancho = imagen.shape[:2]
    union = [min(c[0] for c in cajas), min(c[1] for c in cajas), max(c[2] for c in cajas), max(c[3] for c in cajas)]
    x1, y1, x2, y2 = limites_recorte(union, ancho, alto)
    region = imagen[y1:y2, x1:x2]
    if not region.size:
        return None
    esquinas = buscar_esquinas_placa(region)
    if esquinas is None:
        return None

    esquinas += np.float32([x1, y1])
    area_placa = cv2.contourArea(esquinas)
    for a, b, c, d in cajas:
        marco = np.float32([[a - 5, b - 5], [c + 5, b - 5], [c + 5, d + 5], [a - 5, d + 5]])
        area_comun, _ = cv2.intersectConvexConvex(esquinas, marco)
        if area_comun < COBERTURA_MINIMA_CONTORNO * area_placa:
            return None
    return esquinas


def rectificar_candidata_lateral(
    imagen: np.ndarray, cajas: list[list[float]], *, sin_realce: bool = False,
) -> tuple[np.ndarray, np.ndarray] | None:
    # Amplía el recorte para recuperar bordes que quedaron fuera de las cajas de YOLO.
    if any(contencion_cajas(a, b) < 0.45 for a, b in combinations(cajas, 2)):
        return None
    alto, ancho = imagen.shape[:2]
    izquierda = min(c[0] for c in cajas)
    arriba = min(c[1] for c in cajas)
    derecha = max(c[2] for c in cajas)
    abajo = max(c[3] for c in cajas)
    margen_x, margen_y = round((derecha - izquierda) * 0.08), round((abajo - arriba) * 0.08)
    x1, y1 = max(0, int(izquierda) - margen_x), max(0, int(arriba) - margen_y)
    x2, y2 = min(ancho, int(derecha) + margen_x), min(alto, int(abajo) + margen_y)
    recorte = imagen[y1:y2, x1:x2]
    if not recorte.size:
        return None
    # Cada máscara localiza las esquinas. La rectificación siempre parte del recorte original.
    if sin_realce:
        esquinas = buscar_esquinas_placa(recorte, BRILLO_MINIMO_LATERAL_SIN_REALCE)
    else:
        esquinas = buscar_esquinas_placa(cv2.convertScaleAbs(recorte, alpha=1.7))
    if esquinas is None:
        return None
    esquinas_globales = esquinas + np.float32([x1, y1])
    area = cv2.contourArea(esquinas)
    for a, b, c, d in cajas:
        marco = np.float32([[a, b], [c, b], [c, d], [a, d]])
        interseccion, _ = cv2.intersectConvexConvex(esquinas_globales, marco)
        if interseccion < 0.50 * min(area, (c - a) * (d - b)):
            return None
    return rectificar_placa(recorte, esquinas, 560, 280), esquinas_globales


def aislar_caracteres_laterales(binaria: np.ndarray) -> np.ndarray | None:
    alto, ancho = binaria.shape
    _, etiquetas, regiones, _ = cv2.connectedComponentsWithStats(255 - binaria)
    caracteres = [
        i for i, (x, y, w, h, area) in enumerate(regiones[1:], 1)
        if 0.32 * alto <= h < 0.98 * alto and 0.027 * ancho < w < 0.23 * ancho
        and area > 0.12 * w * h and 0 < x < x + w < ancho and 0 < y < y + h < alto
    ]
    if len(caracteres) != 6:
        return None
    mascara = np.isin(etiquetas, caracteres)
    filas, columnas = np.where(mascara)
    franja = mascara[filas.min():filas.max() + 1, columnas.min():columnas.max() + 1]
    return np.where(franja, 0, 255).astype(np.uint8)


def preparar_vistas_laterales(rectificada: np.ndarray) -> dict[str, np.ndarray]:
    # Estima el fondo para compensar iluminación desigual y genera variantes de contraste.
    gris = cv2.cvtColor(rectificada, cv2.COLOR_BGR2GRAY)
    fondo = cv2.GaussianBlur(gris, (0, 0), 27)
    franja = cv2.divide(gris, np.maximum(fondo, 1), scale=200)[14:215, 14:546]
    _, otsu = cv2.threshold(franja, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    adaptativa = cv2.adaptiveThreshold(franja, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 71, 9)
    entradas = {"gris": franja, "otsu": otsu, "adaptativa": adaptativa}
    caracteres = aislar_caracteres_laterales(otsu)
    if caracteres is not None:
        entradas["caracteres"] = caracteres
    return {
        nombre: cv2.copyMakeBorder(vista, 16, 16, 16, 16, cv2.BORDER_CONSTANT, value=255)
        for nombre, vista in entradas.items()
    }


def leer_placa_lateral(imagen, tesseract, lector, detecciones, diagnostico) -> tuple[str, float] | None:
    # Prueba primero el contorno con realce y luego con un umbral de brillo menor.
    cajas = [caja["xyxy"] for caja in detecciones]
    esquinas_previas = None
    for sin_realce in (False, True):
        candidata = rectificar_candidata_lateral(imagen, cajas, sin_realce=sin_realce)
        if candidata is None:
            continue
        rectificada, esquinas = candidata
        if np.array_equal(esquinas, esquinas_previas):
            continue
        esquinas_previas = esquinas
        sufijo = "_sin_realce" if sin_realce else ""
        diagnostico.rescate_lateral.update(
            estado="sin confirmar", esquinas_xy=esquinas.tolist(),
            metodo_contorno="sin realce" if sin_realce else "con realce",
        )
        diagnostico.imagenes[f"placa_rectificada_lateral{sufijo}.png"] = rectificada
        lectura = leer_lateral_rectificada(imagen, rectificada, esquinas, tesseract, lector, diagnostico, sufijo)
        if lectura is not None:
            return lectura
    return None


def leer_lateral_rectificada(imagen, rectificada, esquinas, tesseract, lector, diagnostico, sufijo) -> tuple[str, float] | None:
    # Tesseract debe proponer una matrícula válida en al menos dos variantes.
    votos = {}
    for nombre, vista in preparar_vistas_laterales(rectificada).items():
        filas = leer_lineas(tesseract, vista, 7, diagnostico, f"lateral{sufijo}_{nombre}", restringir_caracteres=False)
        if len(filas) != 1:
            continue
        texto, confianza = filas[0]
        lectura = FORMATO_CON_SEPARADOR.fullmatch(texto)
        if lectura and confianza >= UMBRAL_OCR:
            votos.setdefault("".join(lectura.groups()), []).append(confianza)
    if len(votos) != 1:
        return None
    placa, confianzas = next(iter(votos.items()))
    if len(confianzas) < 2:
        return None

    # EasyOCR verifica el texto sobre vistas de la placa que ya se localizó y rectificó.
    vistas_easyocr = preparar_vistas_laterales(rectificar_placa(imagen, esquinas, 560, 280))
    lecturas = []
    with bloqueo_easyocr:
        for nombre in ("gris", "caracteres" if "caracteres" in vistas_easyocr else "otsu"):
            vista = vistas_easyocr[nombre]
            etiqueta = f"easyocr_lateral{sufijo}_{nombre}"
            diagnostico.imagenes[f"{etiqueta}.png"] = vista
            filas = lector.recognize(vista, allowlist="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", workers=0)
            lineas = [(texto, float(confianza)) for _, texto, confianza in filas]
            diagnostico.lecturas_ocr[etiqueta] = lineas
            lecturas.extend(lineas)
    firmes = {texto for texto, confianza in lecturas if confianza >= UMBRAL_EASYOCR_LATERAL and FORMATO_PLACA.fullmatch(texto)}
    if firmes != {placa}:
        diagnostico.rescate_lateral["estado"] = "sin coincidencia entre OCR"
        return None
    confianza_easyocr = max(confianza for texto, confianza in lecturas if texto == placa)
    diagnostico.rescate_lateral.update(estado="confirmada", confianza_easyocr=round(confianza_easyocr, 4))
    return placa, min(confianzas)


def procesar_captura(
    detector: YOLO, tesseract: str, contenido: bytearray, diagnostico: DiagnosticoCaptura, lector_lateral=None,
    *, fastplate=None, escalas: tuple[int, ...] = (320, 640),
) -> dict:
    # Coordina la detección, la lectura base y el reintento lateral opcional.
    validar_jpeg(contenido)
    diagnostico.original = contenido
    imagen = cv2.imdecode(np.frombuffer(contenido, dtype=np.uint8), cv2.IMREAD_COLOR)
    if imagen is None:
        raise HTTPException(400, "OpenCV no pudo decodificar el JPEG.")
    alto, ancho = imagen.shape[:2]
    diagnostico.resolucion = {"ancho": ancho, "alto": alto}

    # Se prueba la primera escala de YOLO y solo se usa la siguiente si no hay cajas.
    inicio_deteccion = perf_counter()
    with bloqueo_detector:
        for tamano in escalas:
            prediccion = detector.predict(
                source=imagen, imgsz=tamano, conf=UMBRAL_DETECTOR, device="cpu", verbose=False,
            )[0]
            cajas = prediccion.boxes
            diagnostico.detecciones.append({
                "tamano_entrada_yolo": tamano,
                "cajas": [
                    {"xyxy": coordenadas, "confianza": round(confianza, 4)}
                    for coordenadas, confianza in zip(cajas.xyxy.tolist(), cajas.conf.tolist())
                ],
            })
            if len(cajas):
                break
        # Rescate para placas pequeñas o con baja confianza: se buscan
        # candidatas con forma de placa y solo se aceptan si el OCR lee
        # una matrícula válida. Sin candidata válida, el fotograma sigue
        # contando como vacío para el rearme automático.
        candidatas_rescate = []
        if not diagnostico.detecciones or not diagnostico.detecciones[-1]["cajas"]:
            prediccion_rescate = detector.predict(
                source=imagen, imgsz=TAMANO_RESCATE_YOLO, conf=UMBRAL_RESCATE_DETECTOR,
                device="cpu", verbose=False,
            )[0]
            for coordenadas, confianza in zip(
                prediccion_rescate.boxes.xyxy.tolist(), prediccion_rescate.boxes.conf.tolist()
            ):
                x1, y1, x2, y2 = coordenadas
                ancho_caja, alto_caja = x2 - x1, y2 - y1
                if ancho_caja < 70 or alto_caja < 18 or not 1.8 <= ancho_caja / alto_caja <= 4.5:
                    continue
                candidatas_rescate.append((
                    confianza,
                    {"xyxy": [float(v) for v in coordenadas], "confianza": round(confianza, 4)},
                ))
            candidatas_rescate.sort(key=lambda item: item[0], reverse=True)
    deteccion_ms = round((perf_counter() - inicio_deteccion) * 1000, 1)

    resultado_rescate = None
    inicio_lectura_rescate = perf_counter()
    if not diagnostico.detecciones or not diagnostico.detecciones[-1]["cajas"]:
        aceptada_rescate = None
        metodo_rescate = "yolo960"
        for _, caja_rescate in candidatas_rescate[:3]:
            temporal = DiagnosticoCaptura()
            try:
                prueba = leer_captura_base(imagen, tesseract, [caja_rescate], temporal, fastplate=fastplate)
            except Exception:
                continue
            if prueba.get("decision") != "NO CONCLUYENTE" or prueba.get("placa") is not None:
                aceptada_rescate = caja_rescate
                resultado_rescate = prueba
                # Se reutiliza la lectura de validación para no repetir el OCR.
                diagnostico.imagenes.update(temporal.imagenes)
                diagnostico.entradas_ocr.update(temporal.entradas_ocr)
                diagnostico.lecturas_ocr.update(temporal.lecturas_ocr)
                diagnostico.recorte_xyxy = temporal.recorte_xyxy
                diagnostico.esquinas_placa_xy = temporal.esquinas_placa_xy
                diagnostico.cajas_agrupadas = temporal.cajas_agrupadas
                break

        # Último recurso: contornos rectangulares validados por el mismo OCR.
        if resultado_rescate is None and fastplate is not None:
            metodo_rescate = "contorno"
            for caja_contorno in buscar_candidatas_contorno(imagen):
                temporal = DiagnosticoCaptura()
                try:
                    prueba = leer_captura_base(imagen, tesseract, [caja_contorno], temporal, fastplate=fastplate)
                except Exception:
                    continue
                # A diferencia del rescate YOLO, aquí solo cuenta una lectura
                # firme: una matrícula tentativa de baja confianza en un
                # contorno falso no debe detener la búsqueda ni bloquear el rearme.
                if prueba.get("decision") != "NO CONCLUYENTE":
                    aceptada_rescate = caja_contorno
                    resultado_rescate = prueba
                    diagnostico.imagenes.update(temporal.imagenes)
                    diagnostico.entradas_ocr.update(temporal.entradas_ocr)
                    diagnostico.lecturas_ocr.update(temporal.lecturas_ocr)
                    diagnostico.recorte_xyxy = temporal.recorte_xyxy
                    diagnostico.esquinas_placa_xy = temporal.esquinas_placa_xy
                    diagnostico.cajas_agrupadas = temporal.cajas_agrupadas
                    break

        diagnostico.detecciones.append({
            "tamano_entrada_yolo": TAMANO_RESCATE_YOLO,
            "rescate": True,
            "metodo_rescate": metodo_rescate,
            "cajas": [aceptada_rescate] if aceptada_rescate else [],
        })

    detecciones = diagnostico.detecciones[-1]["cajas"]
    if resultado_rescate is not None:
        resultado = resultado_rescate
        resultado["deteccion_ms"] = deteccion_ms
        resultado["lectura_ms"] = round((perf_counter() - inicio_lectura_rescate) * 1000, 1)
    else:
        inicio_lectura = perf_counter()
        resultado = leer_captura_base(imagen, tesseract, detecciones, diagnostico, fastplate=fastplate)
        resultado["deteccion_ms"] = deteccion_ms
        resultado["lectura_ms"] = round((perf_counter() - inicio_lectura) * 1000, 1)
    if fastplate is not None or lector_lateral is None or resultado["decision"] != "NO CONCLUYENTE" or not detecciones:
        return resultado
    if resultado["motivo"] == "Tesseract produjo lecturas de matrícula distintas.":
        return resultado

    # El reintento parte de una abstención y conserva su motivo en el diagnóstico.
    diagnostico.rescate_lateral = {"estado": "sin confirmar", "motivo_original": resultado["motivo"]}
    try:
        confirmada = leer_placa_lateral(imagen, tesseract, lector_lateral, detecciones, diagnostico)
    except (OSError, RuntimeError, subprocess.TimeoutExpired, cv2.error) as error:
        diagnostico.rescate_lateral.update(estado="error", error=type(error).__name__)
        logger.warning("Falló el reintento de OCR lateral: %s", error)
        return resultado
    if confirmada is None:
        return resultado
    placa, confianza = confirmada
    resultado["confianza_detector"] = max(caja["confianza"] for caja in detecciones)
    return consultar_placa(placa, confianza, resultado, "Lectura lateral confirmada por ambos OCR y consultada en SQLite.")


def leer_captura_base(
    imagen, tesseract: str, detecciones: list[dict], diagnostico: DiagnosticoCaptura, *, fastplate=None,
) -> dict:
    # Se mantiene NO CONCLUYENTE hasta contar con una sola lectura firme.
    resultado = {
        "placa": None,
        "decision": "NO CONCLUYENTE",
        "motivo": "No se detectó una placa sobre el umbral.",
        "confianza_detector": None,
        "confianza_ocr": None,
    }
    if not detecciones:
        return resultado
    alto, ancho = imagen.shape[:2]
    anotada = imagen.copy()
    for caja in detecciones:
        x1, y1, x2, y2 = map(int, caja["xyxy"])
        cv2.rectangle(anotada, (x1, y1), (x2, y2), (0, 220, 0), 2)
    diagnostico.imagenes["detecciones.jpg"] = anotada
    diagnostico.cajas_agrupadas = 1
    coordenadas = max(detecciones, key=lambda caja: caja["confianza"])
    limite = coordenadas["xyxy"]
    esquinas = None
    if len(detecciones) > 1:
        esquinas = buscar_placa_compartida(imagen, [caja["xyxy"] for caja in detecciones])
        if esquinas is None:
            diagnostico.cajas_agrupadas = 0
            resultado["motivo"] = "Se detectaron varias placas candidatas."
            return resultado
        diagnostico.cajas_agrupadas = len(detecciones)
        izquierda, arriba = esquinas.min(axis=0).tolist()
        derecha, abajo = esquinas.max(axis=0).tolist()
        limite = [min(limite[0], izquierda), min(limite[1], arriba), max(limite[2], derecha), max(limite[3], abajo)]

    resultado["confianza_detector"] = coordenadas["confianza"]
    x1, y1, x2, y2 = limites_recorte(limite, ancho, alto)
    recorte = imagen[y1:y2, x1:x2]
    if not recorte.size:
        resultado["motivo"] = "El detector entregó un recorte vacío."
        return resultado
    diagnostico.imagenes["recorte_yolo.png"] = recorte
    diagnostico.recorte_xyxy = [x1, y1, x2, y2]
    # Las esquinas locales sirven para rectificar el recorte. Las globales se dibujan en la foto.
    origen = np.float32([x1, y1])
    esquinas_recorte = buscar_esquinas_placa(recorte) if esquinas is None else esquinas - origen
    if esquinas_recorte is not None:
        esquinas_original = esquinas_recorte + origen
        diagnostico.esquinas_placa_xy = esquinas_original.tolist()
        con_esquinas = anotada.copy()
        cv2.polylines(con_esquinas, [esquinas_original.astype(np.int32)], True, (0, 180, 255), 2)
        diagnostico.imagenes["esquinas_placa.jpg"] = con_esquinas
        diagnostico.imagenes["placa_rectificada.png"] = rectificar_placa(recorte, esquinas_recorte, 640, 320)

    if fastplate is not None:
        return leer_recorte_fastplate(fastplate, recorte, diagnostico, resultado)

    try:
        candidatas = reconocer_placa(tesseract, recorte, diagnostico, esquinas_recorte)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        logger.warning("Falló Tesseract: %s", error)
        raise HTTPException(503, "Tesseract no pudo procesar la imagen.") from error

    if not candidatas:
        resultado["motivo"] = "Tesseract no leyó una matrícula con formato ABC123 o ABC12D."
        return resultado
    confiables = [(placa, confianza) for placa, confianza in candidatas.items() if confianza >= UMBRAL_OCR]
    if len(confiables) > 1:
        resultado["motivo"] = "Tesseract produjo lecturas de matrícula distintas."
        return resultado
    if not confiables:
        if len(candidatas) == 1:
            # La respuesta puede incluir una lectura tentativa para facilitar la revisión.
            placa, confianza = next(iter(candidatas.items()))
            resultado.update(placa=placa, confianza_ocr=round(confianza, 4))
        resultado["motivo"] = "La lectura quedó por debajo del umbral de Tesseract."
        return resultado

    placa, confianza = confiables[0]
    return consultar_placa(placa, confianza, resultado, "Lectura aceptada y consulta exacta a SQLite completada.")


def _leer_fastplate(lector, recorte: np.ndarray, diagnostico: DiagnosticoCaptura, clave: str) -> tuple[str, float]:
    # Se usa el recorte en color. ONNX aplica el tamaño de entrada del modelo.
    rgb = cv2.cvtColor(recorte, cv2.COLOR_BGR2RGB)
    prediccion = lector.run_one(rgb, return_confidence=True)
    placa = prediccion.plate or ""
    # El modelo tiene posiciones de relleno al final. Solo cuentan los caracteres leídos.
    confianza = float(min(prediccion.char_probs[:len(placa)])) if placa else 0.0
    diagnostico.lecturas_ocr[clave] = [(placa, confianza)]
    return placa, confianza


def leer_recorte_fastplate(lector, recorte: np.ndarray, diagnostico: DiagnosticoCaptura, resultado: dict) -> dict:
    placa, confianza = _leer_fastplate(lector, recorte, diagnostico, "fastplate_color")
    if FORMATO_PLACA.fullmatch(placa) and confianza >= UMBRAL_FASTPLATE:
        return consultar_placa(placa, confianza, resultado, "Lectura de FastPlateOCR aceptada y consultada en SQLite.")

    # Respaldo: el borde, los tornillos y el texto inferior de la placa
    # sintética suelen leerse como un carácter extra a mayor distancia.
    # Recortar hacia el interior elimina esos elementos sin tocar la
    # matrícula; se prueban tres márgenes y se conserva la mejor lectura.
    alto, ancho = recorte.shape[:2]
    mejor_interior: tuple[str, float] | None = None
    for fraccion in (0.10, 0.14, 0.18):
        interior = recorte[
            int(alto * fraccion):int(alto * (1 - fraccion)),
            int(ancho * fraccion):int(ancho * (1 - fraccion)),
        ]
        if not interior.size or interior.shape[0] < 5 or interior.shape[1] < 5:
            continue
        clave = f"fastplate_interior{int(fraccion * 100)}"
        placa_interior, confianza_interior = _leer_fastplate(lector, interior, diagnostico, clave)
        if FORMATO_PLACA.fullmatch(placa_interior) and (
            mejor_interior is None or confianza_interior > mejor_interior[1]
        ):
            mejor_interior = (placa_interior, confianza_interior)
        if mejor_interior is not None and mejor_interior[1] >= 0.90:
            break
    if mejor_interior is not None and mejor_interior[1] >= UMBRAL_FASTPLATE:
        return consultar_placa(
            mejor_interior[0], mejor_interior[1], resultado,
            "Lectura de FastPlateOCR aceptada y consultada en SQLite.",
        )

    # Respaldo de realce: si el recorte llegó pequeño o borroso, se prueban el
    # recorte ampliado con Lanczos+unsharp y, si existe, la vista rectificada.
    mejor_realce: tuple[str, float] | None = None
    candidatas_realce = [_mejorar_para_ocr(recorte)]
    rectificada = diagnostico.imagenes.get("placa_rectificada.png")
    if isinstance(rectificada, np.ndarray) and rectificada.size:
        candidatas_realce.append(_mejorar_para_ocr(rectificada))
    for indice, candidata_realce in enumerate(candidatas_realce):
        placa_realce, confianza_realce = _leer_fastplate(
            lector, candidata_realce, diagnostico, f"fastplate_realce{indice}",
        )
        if FORMATO_PLACA.fullmatch(placa_realce) and (
            mejor_realce is None or confianza_realce > mejor_realce[1]
        ):
            mejor_realce = (placa_realce, confianza_realce)
    if mejor_realce is not None and mejor_realce[1] >= UMBRAL_FASTPLATE:
        return consultar_placa(
            mejor_realce[0], mejor_realce[1], resultado,
            "Lectura de FastPlateOCR aceptada tras realzar el recorte y consultada en SQLite.",
        )

    # Sin lectura aceptada se conserva la tentativa válida, si existe.
    if not FORMATO_PLACA.fullmatch(placa) and mejor_interior is not None:
        placa, confianza = mejor_interior
    if mejor_realce is not None and (
        not FORMATO_PLACA.fullmatch(placa) or mejor_realce[1] > confianza
    ):
        placa, confianza = mejor_realce
    if not FORMATO_PLACA.fullmatch(placa):
        resultado["motivo"] = "FastPlateOCR no leyó una matrícula con formato ABC123 o ABC12D."
        return resultado
    resultado.update(placa=placa, confianza_ocr=round(confianza, 4))
    resultado["motivo"] = "La lectura quedó por debajo del umbral de FastPlateOCR."
    return resultado


def consultar_placa(placa: str, confianza: float, resultado: dict, motivo: str) -> dict:
    # Consulta la matrícula aceptada por igualdad exacta en la tabla placas.
    resultado.update(placa=placa, confianza_ocr=round(confianza, 4))
    try:
        with closing(abrir_bd()) as bd:
            existe = bd.execute("SELECT 1 FROM placas WHERE placa = ?", (placa,)).fetchone()
    except sqlite3.Error as error:
        logger.warning("Falló la consulta a SQLite: %s", error)
        raise HTTPException(503, "No se pudo consultar el registro de placas.") from error

    resultado["decision"] = "REGISTRADA" if existe else "NO REGISTRADA"
    resultado["motivo"] = motivo
    return resultado


async def analizar_captura(
    app: FastAPI, captura_id: str, contenido: bytearray, *, automatica: bool = False,
) -> tuple[dict, DiagnosticoCaptura]:
    # Este tiempo empieza tras recibir el JPEG y termina al decidir.
    inicio = perf_counter()
    diagnostico = DiagnosticoCaptura()
    fastplate = app.state.fastplate
    try:
        resultado = await run_in_threadpool(
            procesar_captura, app.state.detector, app.state.tesseract, contenido, diagnostico,
            app.state.lector_lateral, fastplate=fastplate,
            escalas=getattr(app.state, "escalas_yolo", (320, 640)),
        )
    except Exception as error:
        if not automatica and diagnostico.original is not None:
            motivo = error.detail if isinstance(error, HTTPException) else type(error).__name__
            await run_in_threadpool(diagnostico.guardar, captura_id, {"captura_id": captura_id, "error": motivo})
        raise
    motor = "fastplate" if fastplate is not None else "tesseract"
    if diagnostico.rescate_lateral and diagnostico.rescate_lateral["estado"] == "confirmada":
        motor = "tesseract+easyocr"
    decision = {
        "captura_id": captura_id,
        **resultado,
        "ocr": motor,
        "simulada": False,
        "origen": "automatico" if automatica else "manual",
        "procesamiento_ms": round((perf_counter() - inicio) * 1000, 1),
    }
    return decision, diagnostico


MOVIMIENTOS_POR_PLACA: dict[str, str] = {}


def _saludos_segun_hora(hora: int) -> tuple[str, str]:
    if hora < 12:
        return "Buenos días", "Buen día"
    if hora < 19:
        return "Buenas tardes", "Buenas tardes"
    return "Buenas noches", "Buenas noches"


def anotar_movimiento_audio(decision: dict) -> dict:
    # Con una sola cámara, el sentido se modela por placa: el primer
    # registro tras el rearme es un ingreso y el siguiente, una salida.
    # Este estado solo avanza en registrar_captura, es decir, una vez por
    # evento publicado (no en cada fotograma analizado).
    placa = decision.get("placa")
    placa_valida = isinstance(placa, str) and FORMATO_PLACA.fullmatch(placa)
    # Deletrear la placa en el audio ayuda a que la voz la pronuncie carácter a carácter.
    placa_audio = " ".join(placa) if placa_valida else ""
    decision["movimiento"] = None
    if not placa_valida:
        decision["mensaje_audio"] = (
            "Lectura no concluyente. No se identificó la placa."
            if decision.get("decision") == "NO CONCLUYENTE" else None
        )
        return decision
    if decision.get("decision") == "REGISTRADA":
        movimiento = "salida" if MOVIMIENTOS_POR_PLACA.get(placa) == "ingreso" else "ingreso"
        MOVIMIENTOS_POR_PLACA[placa] = movimiento
        saludo_ingreso, saludo_salida = _saludos_segun_hora(datetime.now().astimezone().hour)
        if movimiento == "ingreso":
            # La placa va al medio de la frase: si quedara al final, la voz
            # neural a veces atenúa o pierde su última letra.
            mensaje = f"{saludo_ingreso}. Ingreso registrado, placa {placa_audio}. Bienvenido."
        else:
            mensaje = f"Gracias por preferirnos. {saludo_salida}."
        decision["movimiento"] = movimiento
        decision["mensaje_audio"] = mensaje
    elif decision.get("decision") == "NO REGISTRADA":
        decision["mensaje_audio"] = f"Acceso denegado. La placa {placa_audio} no está registrada."
    elif decision.get("decision") == "NO CONCLUYENTE":
        # Igual que en el ingreso: palabras después de la placa deletreada para
        # que su última letra no quede en el final, donde la voz la atenúa.
        decision["mensaje_audio"] = f"No se pudo confirmar la placa {placa_audio}. Lectura no concluyente, intente de nuevo."
    else:
        decision["mensaje_audio"] = None
    return decision


_LOCK_AUDIO = Lock()
_VOZ_PIPER = None


def _modelo_piper() -> Path | None:
    configurado = os.getenv("PLACAS_AUDIO_PIPER_MODELO", "").strip()
    if configurado:
        ruta = Path(configurado).expanduser()
        return ruta if ruta.is_file() else None
    for ruta in (
        Path.home() / ".local/share/proyecto-placas/piper/es_MX-claude-high.onnx",
        Path(__file__).resolve().parent / "modelos" / "piper" / "es_MX-claude-high.onnx",
    ):
        if ruta.is_file():
            return ruta
    return None


# WAV por evento: el panel del teléfono reproduce la misma voz de Piper por
# HTTP, porque Chrome Android descarta speechSynthesis cuando el anuncio no
# nace de un gesto del usuario (llega por websocket), pero sí permite un
# <audio> después de tocar el botón de voz una vez.
ANUNCIOS_DIR = Path(tempfile.gettempdir()) / "placas_anuncios"


def _ruta_anuncio(captura_id: str) -> Path:
    return ANUNCIOS_DIR / f"{captura_id}.wav"


def _barrer_anuncios_viejos() -> None:
    # Conserva solo los WAV recientes; el panel los pide pocos segundos
    # después del evento.
    try:
        ahora = datetime.now().timestamp()
        for archivo in ANUNCIOS_DIR.glob("*.wav"):
            try:
                if ahora - archivo.stat().st_mtime > 600:
                    archivo.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _sintetizar_piper(mensaje: str, ruta: Path) -> bool:
    # Escribe el anuncio en `ruta` con renombre atómico (el panel nunca lee
    # un WAV a medio escribir). La voz cargada se reutiliza entre mensajes.
    global _VOZ_PIPER
    modelo = _modelo_piper()
    if modelo is None:
        return False
    try:
        import wave

        try:
            from piper_tts import PiperVoice
        except ImportError:
            from piper import PiperVoice
        if _VOZ_PIPER is None:
            _VOZ_PIPER = PiperVoice.load(str(modelo))
        ruta.parent.mkdir(parents=True, exist_ok=True)
        temporal = ruta.parent / (ruta.stem + ".tmp.wav")
        with wave.open(str(temporal), "wb") as wav:
            _VOZ_PIPER.synthesize_wav(mensaje, wav)
            # 0,25 s de silencio al final: si el reproductor recorta la
            # cola del archivo, lo que se pierde es silencio, no fonemas.
            silencio = b"\x00" * (wav.getnchannels() * wav.getsampwidth())
            wav.writeframes(silencio * int(wav.getframerate() * 0.25))
        temporal.replace(ruta)
        return True
    except Exception as error:
        logger.warning("Falló la voz Piper al sintetizar el anuncio: %s", error)
        return False


def _sintetizar_espeak(mensaje: str, ruta: Path) -> bool:
    # Respaldo a archivo si Piper no está disponible: la misma voz femenina
    # del altavoz, pero escrita a WAV para que el panel también la oiga.
    voz = os.getenv("PLACAS_AUDIO_VOZ_ESPEAK", "es-la+f3").strip() or "es-la+f3"
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if not espeak:
        return False
    try:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        temporal = ruta.parent / (ruta.stem + ".tmp.wav")
        subprocess.run(
            [espeak, "-v", voz, "-s", "160", "-w", str(temporal), mensaje],
            check=True, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        temporal.replace(ruta)
        return True
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("Falló espeak-ng al sintetizar el anuncio: %s", error)
        return False


def _reproducir_wav(ruta: Path) -> None:
    reproductor = shutil.which("paplay") or shutil.which("pw-play") or shutil.which("aplay")
    if reproductor is None:
        return
    try:
        subprocess.run([reproductor, str(ruta)], timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("No se pudo reproducir el anuncio en el servidor: %s", error)


def _decir_con_espeak(mensaje: str) -> None:
    # Respaldo si Piper no está instalado: variante femenina de espeak-ng.
    voz = os.getenv("PLACAS_AUDIO_VOZ_ESPEAK", "es-la+f3").strip() or "es-la+f3"
    try:
        espeak = shutil.which("espeak-ng") or shutil.which("espeak")
        if espeak:
            subprocess.Popen(
                [espeak, "-v", voz, "-s", "160", mensaje],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return
        spd_say = shutil.which("spd-say")
        if spd_say:
            subprocess.Popen(
                [spd_say, "-l", "es", "-t", "female1", mensaje],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except (OSError, ValueError) as error:
        logger.warning("No se pudo reproducir el audio en el servidor: %s", error)


def _decir_en_hilo(mensaje: str, captura_id: str | None) -> None:
    with _LOCK_AUDIO:
        ruta: Path | None = None
        if captura_id and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", captura_id):
            # El WAV se genera siempre que hay captura_id, aunque el altavoz
            # del PC esté apagado: es lo que reproduce el panel del teléfono.
            candidata = _ruta_anuncio(captura_id)
            if _sintetizar_piper(mensaje, candidata) or _sintetizar_espeak(mensaje, candidata):
                _barrer_anuncios_viejos()
                ruta = candidata
        if ruta is None:
            # Sin WAV reutilizable (evento sin id o síntesis fallida): solo
            # altavoz, a un temporal que se borra al terminar.
            if not audio_servidor_activado():
                return
            descriptor, nombre_wav = tempfile.mkstemp(suffix=".wav", prefix="placas_audio_")
            os.close(descriptor)
            temporal = Path(nombre_wav)
            try:
                if _sintetizar_piper(mensaje, temporal):
                    _reproducir_wav(temporal)
                else:
                    _decir_con_espeak(mensaje)
            finally:
                temporal.unlink(missing_ok=True)
            return
        if audio_servidor_activado():
            _reproducir_wav(ruta)


def hablar_en_servidor(mensaje: str | None, captura_id: str | None = None) -> None:
    # Anuncio por evento. Se prefiere la voz neural de Piper
    # (PLACAS_AUDIO_PIPER_MODELO) y, si no está, una variante femenina de
    # espeak-ng. El WAV queda en ANUNCIOS_DIR para que el panel del teléfono
    # reproduzca la misma voz por HTTP (ver ver_anuncio); el altavoz del PC
    # suena solo si la voz del servidor está activa, y el panel puede apagar
    # una salida sin apagar la otra. La síntesis corre en un hilo para no
    # bloquear la captura ni la publicación MQTT.
    if not mensaje:
        return
    Thread(target=_decir_en_hilo, args=(mensaje, captura_id), daemon=True).start()


async def registrar_captura(
    decision: dict, diagnostico: DiagnosticoCaptura, *, metricas: dict | None = None,
) -> None:
    anotar_movimiento_audio(decision)
    captura_id = decision["captura_id"]
    # Primero guarda la evidencia. Después publica el resultado y la referencia a la carpeta.
    inicio = perf_counter()
    decision["evidencia"] = await run_in_threadpool(diagnostico.guardar, captura_id, decision)
    if metricas is not None:
        metricas.update(
            evento_id=captura_id, guardado_ms=round((perf_counter() - inicio) * 1000, 1),
            evidencia_completa=decision["evidencia"]["completa"],
        )
    inicio = perf_counter()
    try:
        await run_in_threadpool(publicador_mqtt.publicar, json.dumps(decision))
    except (OSError, MQTTException, RuntimeError) as error:
        if metricas is not None:
            metricas["mqtt_ok"] = False
        logger.warning("Error al publicar %s: %s", captura_id, error)
        raise HTTPException(503, "No se pudo publicar la decisión en Mosquitto.") from error
    else:
        if metricas is not None:
            metricas["mqtt_ok"] = True
        hablar_en_servidor(decision.get("mensaje_audio"), captura_id)
    finally:
        if metricas is not None:
            metricas["mqtt_ms"] = round((perf_counter() - inicio) * 1000, 1)


@app.post("/capturas")
async def recibir_captura(
    request: Request,
    captura_id: Annotated[str, Query(pattern=r"^[A-Za-z0-9_-]{1,64}$")],
) -> dict:
    # CameraWebServer envía el JPEG como cuerpo HTTP y el ID en la URL.
    tipo = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if tipo != "image/jpeg":
        raise HTTPException(415, "Envía el JPEG con Content-Type: image/jpeg.")

    # Lee en bloques y corta la carga al superar el límite de bytes.
    contenido = bytearray()
    async for bloque in request.stream():
        if len(contenido) + len(bloque) > MAX_JPEG_BYTES:
            raise HTTPException(413, "El JPEG supera los 5 MiB.")
        contenido.extend(bloque)

    decision, diagnostico = await analizar_captura(request.app, captura_id, contenido)
    await registrar_captura(decision, diagnostico)
    return decision


async def pedir_fotograma(cliente: httpx.AsyncClient, url: httpx.URL) -> tuple[bytearray, str | None]:
    async with cliente.stream("GET", url, headers={"Cache-Control": "no-cache"}) as respuesta:
        respuesta.raise_for_status()
        tipo = respuesta.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if tipo != "image/jpeg":
            raise HTTPException(415, "La cámara no devolvió un JPEG en /capture.")
        contenido = bytearray()
        async for bloque in respuesta.aiter_bytes():
            if len(contenido) + len(bloque) > MAX_JPEG_BYTES:
                raise HTTPException(413, "El JPEG de la cámara supera los 5 MiB.")
            contenido.extend(bloque)
        return contenido, respuesta.headers.get("x-timestamp")


async def registrar_automatica(
    decision: dict, diagnostico: DiagnosticoCaptura, *, metricas: dict | None = None,
) -> None:
    try:
        await registrar_captura(decision, diagnostico, metricas=metricas)
    except HTTPException as error:
        logger_auto.warning("%s: %s", decision["captura_id"], error.detail)
    referencia = decision["evidencia"]
    logger_auto.info(
        "%s: %s | evidencia: %s%s", decision["captura_id"], decision["decision"],
        referencia["carpeta"] or "sin carpeta", "" if referencia["completa"] else " (incompleta)",
    )


def escribir_metricas_auto(archivo: Path, filas: list[dict]) -> None:
    archivo.parent.mkdir(parents=True, exist_ok=True)
    with archivo.open("a", encoding="utf-8-sig", newline="") as salida:
        csv_sesion = csv.DictWriter(salida, fieldnames=COLUMNAS_METRICAS_AUTO, delimiter=";")
        if salida.tell() == 0:
            csv_sesion.writeheader()
        csv_sesion.writerows(filas)


async def informar_metricas_auto(archivo: Path, filas: list[dict]) -> None:
    # Escribe por lotes para reducir el trabajo de disco en el ciclo de captura.
    try:
        await run_in_threadpool(escribir_metricas_auto, archivo, filas)
    except OSError as error:
        logger_auto.warning("No se pudieron escribir las métricas en %s: %s", archivo, error)
    promedios = []
    for campo, etiqueta in (
        ("jpeg_ms", "JPEG"), ("deteccion_ms", "YOLO"), ("lectura_ms", "OCR/BD"),
        ("procesamiento_ms", "análisis"), ("guardado_ms", "guardado"), ("mqtt_ms", "MQTT"),
    ):
        valores = [fila[campo] for fila in filas if fila.get(campo) is not None and fila["estado"] != "error_camara"]
        if valores:
            promedios.append(f"{etiqueta} {mean(valores):.0f} ms")
    errores = sum(
        fila["estado"] in ("error_camara", "error_analisis", "error_registro") or fila.get("mqtt_ok") is False
        for fila in filas
    )
    repetidos = sum(fila["estado"] == "jpeg_repetido" for fila in filas)
    logger_auto.info("Tiempos medios | %s | errores: %d | JPEG repetidos: %d", " / ".join(promedios) or "sin tiempos", errores, repetidos)
    filas.clear()


async def capturar_automaticamente(app: FastAPI, url: httpx.URL, intervalo: float, detener: asyncio.Event) -> None:
    # Se analiza y, si corresponde, se registra el mismo JPEG recibido de /capture.
    # Se pide un fotograma a la vez para evitar que se acumulen cuadros atrasados.
    paso = PasoAutomatico()
    sesion = uuid4().hex[:10]
    ultimo_timestamp = None
    fotogramas = 0
    ultimo_resumen = 0
    proximo_resumen = perf_counter() + 15
    error_anterior = None
    medir = os.getenv("PLACAS_AUTO_METRICAS") == "1"
    archivo_metricas = EVIDENCIAS_DIR / f"metricas-auto-{sesion}.csv"
    filas = []
    intento = 0
    inicio_anterior = None
    logger_auto.info("Captura automática en %s (intervalo objetivo %.2f s).", url, intervalo)
    if medir:
        logger_auto.info("CSV de diagnóstico: %s", archivo_metricas)
    async with httpx.AsyncClient(timeout=CAMARA_TIMEOUT_S, trust_env=False) as cliente:
        while not detener.is_set():
            inicio = perf_counter()
            espera_objetivo = intervalo
            metricas = None
            if medir:
                intento += 1
                metricas = {
                    "hora_inicio": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                    "intento": intento,
                    "intervalo_intentos_ms": round((inicio - inicio_anterior) * 1000, 1) if inicio_anterior is not None else None,
                    "estado": "error_camara",
                }
                inicio_anterior = inicio
            fase = "camara"
            try:
                contenido, timestamp = await pedir_fotograma(cliente, url)
                if metricas is not None:
                    metricas.update(
                        jpeg_ms=round((perf_counter() - inicio) * 1000, 1),
                        jpeg_bytes=len(contenido), estado="jpeg_repetido",
                    )
                if timestamp is None or timestamp != ultimo_timestamp:
                    fase = "analisis"
                    captura_id = f"auto-{sesion}-{fotogramas + 1}"
                    if metricas is not None:
                        metricas["estado"] = "error_analisis"
                    decision, diagnostico = await analizar_captura(app, captura_id, contenido, automatica=True)
                    resolucion = diagnostico.resolucion
                    if fotogramas == 0 or error_anterior is not None:
                        logger_auto.info("Recibiendo JPEG de la cámara a %dx%d.", resolucion["ancho"], resolucion["alto"])
                    if metricas is not None:
                        metricas.update(
                            captura_id=captura_id, estado="analizado", **resolucion, decision=decision["decision"],
                            procesamiento_ms=decision["procesamiento_ms"],
                            deteccion_ms=decision.get("deteccion_ms"), lectura_ms=decision.get("lectura_ms"),
                            cajas=len(diagnostico.detecciones[-1]["cajas"]), detalle=decision["motivo"],
                        )
                    fotogramas += 1
                    ultimo_timestamp = timestamp
                    app.state.estado_auto.update(
                        ultimo_fotograma=datetime.now().astimezone().isoformat(timespec="milliseconds"),
                        ultimo_error=None,
                        fotogramas=fotogramas,
                    )
                    evidencia = paso.observar(decision, diagnostico)
                    if evidencia is not None:
                        fase = "registro"
                        await registrar_automatica(*evidencia, metricas=metricas)
                error_anterior = None
            except Exception as error:
                # Un fallo inesperado de OCR, ONNX o E/S no debe detener el bucle.
                mensaje = (str(error) or type(error).__name__).splitlines()[0]
                if metricas is not None:
                    metricas.setdefault("jpeg_ms", round((perf_counter() - inicio) * 1000, 1))
                    metricas["estado"] = f"error_{fase}"
                    metricas["detalle"] = mensaje
                if mensaje != error_anterior:
                    logger_auto.warning(
                        "Captura automática (%s): %s. Se volverá a intentar.", type(error).__name__, mensaje,
                    )
                app.state.estado_auto["ultimo_error"] = mensaje
                error_anterior = mensaje
                espera_objetivo = max(1.0, intervalo)

            ahora = perf_counter()
            if metricas is not None:
                metricas["ciclo_ms"] = round((ahora - inicio) * 1000, 1)
                filas.append(metricas)
            if ahora >= proximo_resumen:
                logger_auto.info("Captura automática: %d fotogramas analizados desde el último informe.", fotogramas - ultimo_resumen)
                ultimo_resumen = fotogramas
                proximo_resumen = ahora + 15
                if filas:
                    await informar_metricas_auto(archivo_metricas, filas)
            espera = espera_objetivo - (perf_counter() - inicio)
            if espera > 0:
                try:
                    await asyncio.wait_for(detener.wait(), timeout=espera)
                except TimeoutError:
                    pass

    evidencia = paso.tomar_inconclusa()
    if evidencia is not None:
        cierre = {"estado": "cierre", "hora_inicio": datetime.now().astimezone().isoformat(timespec="milliseconds")} if medir else None
        await registrar_automatica(*evidencia, metricas=cierre)
        if cierre is not None:
            filas.append(cierre)
    if filas:
        await informar_metricas_auto(archivo_metricas, filas)
    app.state.estado_auto["activo"] = False
