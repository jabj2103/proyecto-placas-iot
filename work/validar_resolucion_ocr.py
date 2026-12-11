"""Valida precisión del OCR al bajar resolución/calidad de la cámara.

Toma las 60 capturas controladas (referencia conocida), las recorta al aspecto
de cada resolución de la ESP32-CAM, las re-encodea con la calidad propuesta y
las envía a la API. Así se puede elegir una resolución rápida sin perder
lecturas. Pausa y restaura automático/audio como en las otras pruebas.

Uso:
    python work/validar_resolucion_ocr.py

CSV en resultados/locales/, ignorado por Git.
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import time
from collections import Counter
from pathlib import Path

import cv2
import httpx
import numpy as np

RAIZ = Path(__file__).resolve().parent.parent
BLOQUE = RAIZ / "resultados" / "bloque_controlado"
MANIFIESTO = BLOQUE / "referencias_60.csv"
EVIDENCIAS = BLOQUE / "evidencias_controlado"
REGISTROS = BLOQUE / "Protocolo_pruebas_placas_luz_fija_capturas.registros"
SALIDA = RAIZ / "resultados" / "locales"

# nombre, ancho, alto, calidad JPEG
VARIANTES = [
    ("original-sxga", None, None, None),
    ("hd-q50", 1280, 720, 50),
    ("svga-q40", 800, 600, 40),
    ("vga-q40", 640, 480, 40),
    ("vga-q30", 640, 480, 30),
]

CAMPOS = ["variante", "caso", "referencia", "placa_leida", "decision", "lectura",
          "confianza_ocr", "api_ms", "bytes", "http"]


def cargar_casos() -> list[dict]:
    with MANIFIESTO.open(encoding="utf-8-sig", newline="") as archivo:
        filas = [f for f in csv.DictReader(archivo, delimiter=";") if f["vista"] == "original"]
    filas.sort(key=lambda f: f["caso"])
    casos = []
    for fila in filas:
        datos = json.loads((REGISTROS / f'{fila["caso"]}.json').read_text(encoding="utf-8-sig"))["datos"]
        jpeg = (EVIDENCIAS / datos["evidencia"]["carpeta"] / "original.jpg").read_bytes()
        casos.append({**fila, "jpeg": jpeg})
    return casos


def transformar(jpeg: bytes, ancho: int | None, alto: int | None, calidad: int | None) -> bytes:
    if ancho is None:
        return jpeg
    imagen = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if imagen is None:
        raise ValueError("No se pudo decodificar el JPEG de referencia.")
    objetivo = ancho / alto
    actual = imagen.shape[1] / imagen.shape[0]
    if actual > objetivo:
        nuevo_ancho = int(imagen.shape[0] * objetivo)
        x = (imagen.shape[1] - nuevo_ancho) // 2
        imagen = imagen[:, x:x + nuevo_ancho]
    elif actual < objetivo:
        nuevo_alto = int(imagen.shape[1] / objetivo)
        y = (imagen.shape[0] - nuevo_alto) // 2
        imagen = imagen[y:y + nuevo_alto, :]
    imagen = cv2.resize(imagen, (ancho, alto), interpolation=cv2.INTER_AREA)
    ok, codificado = cv2.imencode(".jpg", imagen, [cv2.IMWRITE_JPEG_QUALITY, calidad])
    if not ok:
        raise ValueError("No se pudo codificar la variante.")
    return codificado.tobytes()


def resumen(filas: list[dict]) -> None:
    conteo = Counter(f["lectura"] for f in filas)
    confianzas = [float(f["confianza_ocr"]) for f in filas if f["confianza_ocr"]]
    api = [float(f["api_ms"]) for f in filas if f["api_ms"]]
    print(
        f"  exactas={conteo['EXACTA']:2} incorrectas={conteo['INCORRECTA']:2} "
        f"inconclusas={conteo['INCONCLUSA']:2} | conf med {statistics.median(confianzas):.3f} | "
        f"API med {statistics.median(api):.0f} ms"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--salida", type=Path, default=SALIDA)
    args = ap.parse_args()

    casos = cargar_casos()
    filas: list[dict] = []
    with httpx.Client(base_url=args.api, timeout=httpx.Timeout(90.0), trust_env=False) as api:
        api.post("/modo-automatico", json={"activar": False})
        api.post("/audio-servidor", json={"activado": False})
        try:
            for nombre, ancho, alto, calidad in VARIANTES:
                print(f"\n{nombre} ({ancho or 'original'}x{alto or 'original'}, q{calidad or '-'})")
                for caso in casos:
                    jpeg = transformar(caso["jpeg"], ancho, alto, calidad)
                    inicio = time.perf_counter()
                    respuesta = api.post(
                        "/capturas",
                        params={"captura_id": f"res-{nombre}-{caso['caso']}"},
                        content=jpeg,
                        headers={"Content-Type": "image/jpeg"},
                    )
                    api_ms = (time.perf_counter() - inicio) * 1000
                    dato = respuesta.json() if respuesta.status_code == 200 else {}
                    if respuesta.status_code != 200:
                        lectura = "error"
                    elif dato.get("decision") == "NO CONCLUYENTE":
                        lectura = "INCONCLUSA"
                    else:
                        lectura = "EXACTA" if dato.get("placa") == caso["referencia"] else "INCORRECTA"
                    filas.append({
                        "variante": nombre, "caso": caso["caso"], "referencia": caso["referencia"],
                        "placa_leida": dato.get("placa"), "decision": dato.get("decision"),
                        "lectura": lectura, "confianza_ocr": dato.get("confianza_ocr"),
                        "api_ms": round(api_ms), "bytes": len(jpeg), "http": respuesta.status_code,
                    })
                resumen([f for f in filas if f["variante"] == nombre])
        finally:
            api.post("/audio-servidor", json={"activado": True})
            api.post("/modo-automatico", json={"activar": True, "camara_url": "http://192.168.1.20"})

    args.salida.mkdir(parents=True, exist_ok=True)
    destino = args.salida / time.strftime("validar_resolucion_%Y%m%d_%H%M%S.csv")
    with destino.open("w", encoding="utf-8-sig", newline="") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=CAMPOS, delimiter=";")
        escritor.writeheader()
        escritor.writerows(filas)
    print(f"\nCSV: {destino}")


if __name__ == "__main__":
    main()
