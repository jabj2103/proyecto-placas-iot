"""Compara el orden de escalas de YOLO sobre las 60 capturas controladas.

Uso:
    python work/comparar_escalas.py

Mide exactitud y tiempo con (640, 320), el orden anterior, y con (320, 640), el orden actual.
No necesita cámara, broker ni API: usa los JPEG y el manifiesto del repositorio.
"""
from __future__ import annotations

import os
import sqlite3
import statistics
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "outputs"))

os.environ.setdefault("PLACAS_FASTPLATE_DIR", str(RAIZ / "work" / "ocr_comparacion" / "modelos" / "fastplate"))
os.environ.setdefault("PLACAS_DB", str(RAIZ / "resultados" / "bloque_controlado" / "placas_controlado.db"))

from huggingface_hub import hf_hub_download  # noqa: E402
from ultralytics import YOLO  # noqa: E402

from api_placas import DiagnosticoCaptura, preparar_fastplate, procesar_captura  # noqa: E402
from Repetir_60_FastPlate import cargar_casos  # noqa: E402

ORDENES = ((640, 320), (320, 640))


def main() -> None:
    pesos = hf_hub_download(
        "Koushim/yolov8-license-plate-detection", "best.pt", local_files_only=True
    )
    detector = YOLO(pesos)
    lector = preparar_fastplate()
    casos = cargar_casos()
    with sqlite3.connect(os.environ["PLACAS_DB"]) as bd:
        permitidas = {fila[0] for fila in bd.execute("SELECT placa FROM placas")}

    print(f"{'orden':>10} {'exactas':>8} {'incorrectas':>12} {'inconclusas':>12} "
          f"{'2a escala':>10} {'det median':>11} {'total median':>13}")
    for escalas in ORDENES:
        exactas = incorrectas = inconclusas = segunda = 0
        detenciones = []
        totales = []
        for caso in casos:
            diagnostico = DiagnosticoCaptura()
            inicio = time.perf_counter()
            resultado = procesar_captura(
                detector, None, caso["jpeg"], diagnostico, fastplate=lector, escalas=escalas
            )
            totales.append((time.perf_counter() - inicio) * 1000)
            detenciones.append(resultado.get("deteccion_ms") or 0.0)
            segunda += len(diagnostico.detecciones) > 1
            placa = resultado.get("placa")
            esperado = "REGISTRADA" if caso["referencia"] in permitidas else "NO REGISTRADA"
            if resultado["decision"] == "NO CONCLUYENTE":
                inconclusas += 1
            elif placa == caso["referencia"] and resultado["decision"] == esperado:
                exactas += 1
            else:
                incorrectas += 1

        print(
            f"{','.join(map(str, escalas)):>10} {exactas:>8} {incorrectas:>12} {inconclusas:>12} "
            f"{segunda:>10} {statistics.median(detenciones):>10.1f} ms {statistics.median(totales):>12.1f} ms"
        )


if __name__ == "__main__":
    main()
