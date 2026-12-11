"""Compara Quality 10 y 15 en SXGA con una matrícula de prueba."""

import os
import re
import sys
from io import BytesIO
from ipaddress import IPv4Address
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx
from PIL import Image


RAIZ = Path(__file__).resolve().parents[1]
RESOLUCION = (1280, 1024)
FOTOS_POR_AJUSTE = 5


def ajustar_calidad(camara, valor):
    respuesta = camara.get("/control", params={"var": "quality", "val": valor})
    respuesta.raise_for_status()
    estado = camara.get("/status")
    estado.raise_for_status()
    if estado.json()["quality"] != valor:
        raise ValueError(f"La cámara no confirmó Quality = {valor}.")


def probar_ajuste(camara, api, calidad, esperada, tablas_piloto):
    ajustar_calidad(camara, calidad)
    print(f"\nQuality = {calidad} (confirmado por la cámara)", flush=True)
    exactas = 0
    tiempos = []
    tamanos = []
    coincidencias = 0
    for numero in range(1, FOTOS_POR_AJUSTE + 1):
        inicio = perf_counter()
        foto = camara.get("/capture", headers={"Cache-Control": "no-cache"})
        tiempos.append(perf_counter() - inicio)
        foto.raise_for_status()
        with Image.open(BytesIO(foto.content), formats=["JPEG"]) as imagen:
            if imagen.size != RESOLUCION:
                raise ValueError(f"La cámara entregó {imagen.width} × {imagen.height}. Selecciona SXGA y repite.")
            if tablas_piloto and imagen.quantization == tablas_piloto:
                coincidencias += 1
        tamanos.append(len(foto.content))

        respuesta = api.post(
            "/capturas", params={"captura_id": f"prueba-quality-{calidad}-{numero}"}, content=foto.content,
            headers={"Content-Type": "image/jpeg"},
        )
        respuesta.raise_for_status()
        resultado = respuesta.json()
        exacta = resultado["decision"] != "NO CONCLUYENTE" and resultado["placa"] == esperada
        exactas += exacta
        placa = resultado["placa"] or "sin lectura"
        print(
            f"  Foto {numero}: {tamanos[-1] / 1000:.1f} kB | {tiempos[-1]:.2f} s | "
            f"{placa} | {resultado['decision']} | {'exacta' if exacta else 'no exacta'}",
            flush=True,
        )

    print(f"Resumen {calidad}: {exactas}/{FOTOS_POR_AJUSTE} exactas | "
          f"{mean(tiempos):.2f} s promedio | {mean(tamanos) / 1000:.1f} kB promedio", flush=True)
    if tablas_piloto:
        print(f"  Tabla JPEG igual a la del piloto: {coincidencias}/{FOTOS_POR_AJUSTE} fotos.")


def main():
    if len(sys.argv) != 3:
        sys.exit("Indica la IP de la ESP32-CAM y la matrícula esperada.")
    ip = IPv4Address(sys.argv[1])
    esperada = sys.argv[2].strip().upper()
    if not re.fullmatch(r"[A-Z]{3}[0-9]{2}[A-Z0-9]", esperada):
        sys.exit("Usa una matrícula como TME584 o ABC12D.")

    pilotos = RAIZ / "resultados" / "locales" / "evidencias_automaticas"
    tablas_piloto = None
    primera = next(pilotos.glob("*/original.jpg"), None)
    if primera:
        with Image.open(primera) as imagen:
            tablas_piloto = imagen.quantization
    else:
        print("No se encontró un JPEG del piloto para comparar sus tablas.")

    with httpx.Client(base_url=f"http://{ip}", timeout=10.0, trust_env=False) as camara:
        estado = camara.get("/status")
        estado.raise_for_status()
        calidad_inicial = estado.json()["quality"]
        print(f"Calidad inicial: {calidad_inicial}. Cargando YOLO y FastPlateOCR...", flush=True)

        with TemporaryDirectory(prefix="placas-quality-") as temporal:
            os.environ.pop("PLACAS_CAMARA_URL", None)
            os.environ.update(
                PLACAS_OCR_MOTOR="fastplate",
                PLACAS_DB=str(RAIZ / "resultados" / "bloque_controlado" / "placas_controlado.db"),
                EVIDENCIAS_DIR=temporal,
                YOLO_CONFIG_DIR=str(Path(temporal) / "yolo"),
                HF_HUB_OFFLINE="1",
            )
            os.environ.setdefault(
                "PLACAS_FASTPLATE_DIR", str(RAIZ / "work" / "ocr_comparacion" / "modelos" / "fastplate"),
            )
            sys.path.insert(0, str(RAIZ / "outputs"))
            import api_placas
            import cv2
            import torch
            from fastapi.testclient import TestClient

            torch.set_num_threads(2)
            cv2.setNumThreads(2)
            with patch.object(api_placas.publicador_mqtt, "publicar"), TestClient(api_placas.app) as api:
                try:
                    for calidad in (10, 15):
                        probar_ajuste(camara, api, calidad, esperada, tablas_piloto)
                finally:
                    ajustar_calidad(camara, calidad_inicial)
                    print(f"\nQuality restaurado a {calidad_inicial}.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Prueba interrumpida: {error}")
