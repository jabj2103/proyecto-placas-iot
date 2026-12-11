"""Barrido de cámara para reducir el tiempo de /capture sin perder lectura.

Aplica varias combinaciones de framesize/calidad/exposición por /control, toma
10 capturas reales por combinación y las envía a la API. Mide jpeg_ms, api_ms,
ciclo total y lectura (placa y confianza). Pausa la captura automática y el
audio del servidor mientras corre, y los restaura al terminar.

Uso:
    python work/barrido_camara_tiempo.py

Los framesize del core 3.3.12 son: VGA=10, SVGA=11, XGA=12, HD=13.
El CSV queda en resultados/locales/, ignorado por Git.
"""
from __future__ import annotations

import argparse
import csv
import statistics
import time
from collections import Counter
from pathlib import Path

import httpx

RAIZ = Path(__file__).resolve().parent.parent
SALIDA = RAIZ / "resultados" / "locales"

# nombre, framesize, calidad, aec, agc, aec_value
CONFIGURACIONES = [
    ("hd-q50-actual", 13, 50, 1, 1, 168),
    ("hd-q30", 13, 30, 1, 1, 168),
    ("svga-q40", 11, 40, 1, 1, 168),
    ("vga-q40", 10, 40, 1, 1, 168),
    ("vga-q30", 10, 30, 1, 1, 168),
    ("vga-q40-exp-fija", 10, 40, 0, 0, 20),
]

CAMPOS = [
    "configuracion", "intentos", "jpeg_ms", "api_ms", "ciclo_ms", "bytes",
    "placa_leida", "decision", "confianza_ocr", "confianza_detector",
    "http", "reintentos", "detalle",
]


def jpeg_valido(contenido: bytes) -> bool:
    return len(contenido) > 100 and contenido.startswith(b"\xff\xd8\xff") and contenido.endswith(b"\xff\xd9")


def aplicar(cliente: httpx.Client, configuracion: tuple) -> None:
    _, framesize, calidad, aec, agc, aec_value = configuracion
    parametros = {
        "framesize": framesize,
        "quality": calidad,
        "aec": aec,
        "agc": agc,
        "aec_value": aec_value,
    }
    for variable, valor in parametros.items():
        respuesta = cliente.get("/control", params={"var": variable, "val": valor})
        respuesta.raise_for_status()
    time.sleep(1.0)


def mediana(valores: list[float]) -> float:
    return statistics.median(valores) if valores else 0.0


def resumen(configuracion: str, filas: list[dict]) -> None:
    buenas = [f for f in filas if f["http"] == 200 and f["jpeg_ms"]]
    jpeg = [float(f["jpeg_ms"]) for f in buenas]
    ciclo = [float(f["ciclo_ms"]) for f in buenas if f["ciclo_ms"]]
    api = [float(f["api_ms"]) for f in buenas if f["api_ms"]]
    placas = Counter(f["placa_leida"] for f in buenas if f["placa_leida"])
    confianzas = [float(f["confianza_ocr"]) for f in buenas if f["confianza_ocr"]]
    dentro = sum(v <= 2000 for v in ciclo)
    print(
        f"{configuracion:18} OK={len(buenas):2}/{len(filas)} | "
        f"jpeg med {mediana(jpeg):6.0f} p90 {sorted(jpeg)[int(.9*(len(jpeg)-1))] if jpeg else 0:6.0f} | "
        f"ciclo med {mediana(ciclo):6.0f} | API med {mediana(api):5.0f} | "
        f"<=2s {dentro:2}/{len(ciclo)} | placas {dict(placas)} | "
        f"conf med {mediana(confianzas):.2f}"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--camara", default="http://192.168.1.20")
    ap.add_argument("--por-config", type=int, default=10)
    ap.add_argument("--salida", type=Path, default=SALIDA)
    args = ap.parse_args()

    filas: list[dict] = []
    with httpx.Client(base_url=args.api, timeout=httpx.Timeout(90.0), trust_env=False) as api, \
         httpx.Client(base_url=args.camara, timeout=httpx.Timeout(50.0), trust_env=False) as camara:
        api.post("/modo-automatico", json={"activar": False})
        api.post("/audio-servidor", json={"activado": False})
        try:
            for configuracion in CONFIGURACIONES:
                nombre = configuracion[0]
                aplicar(camara, configuracion)
                estado = camara.get("/status").json()
                print(f"\n{ nombre } -> framesize={estado.get('framesize')} quality={estado.get('quality')} "
                      f"aec={estado.get('aec')} agc={estado.get('agc')} aec_value={estado.get('aec_value')}")
                for intento in range(1, args.por_config + 1):
                    inicio_ciclo = time.perf_counter()
                    inicio = time.perf_counter()
                    reintentos = 0
                    captura = None
                    for _ in range(2):
                        try:
                            respuesta = camara.get("/capture")
                            if respuesta.status_code == 200 and jpeg_valido(respuesta.content):
                                captura = respuesta
                                break
                        except Exception:
                            pass
                        reintentos += 1
                    jpeg_ms = (time.perf_counter() - inicio) * 1000
                    if captura is None:
                        filas.append({
                            "configuracion": nombre, "intentos": intento, "jpeg_ms": round(jpeg_ms),
                            "api_ms": None, "ciclo_ms": None, "bytes": 0, "placa_leida": None,
                            "decision": "error_camara", "confianza_ocr": None, "confianza_detector": None,
                            "http": 0, "reintentos": reintentos, "detalle": "JPEG no completado tras 2 intentos",
                        })
                        continue

                    captura_id = f"barrido-{nombre}-{intento:02d}"
                    inicio_api = time.perf_counter()
                    respuesta = api.post(
                        "/capturas",
                        params={"captura_id": captura_id},
                        content=captura.content,
                        headers={"Content-Type": "image/jpeg"},
                    )
                    api_ms = (time.perf_counter() - inicio_api) * 1000
                    ciclo_ms = (time.perf_counter() - inicio_ciclo) * 1000
                    dato = respuesta.json() if respuesta.status_code == 200 else {}
                    filas.append({
                        "configuracion": nombre, "intentos": intento, "jpeg_ms": round(jpeg_ms),
                        "api_ms": round(api_ms), "ciclo_ms": round(ciclo_ms), "bytes": len(captura.content),
                        "placa_leida": dato.get("placa"), "decision": dato.get("decision"),
                        "confianza_ocr": dato.get("confianza_ocr"),
                        "confianza_detector": dato.get("confianza_detector"),
                        "http": respuesta.status_code, "reintentos": reintentos,
                        "detalle": "" if respuesta.status_code == 200 else respuesta.text[:120],
                    })
        finally:
            # Vuelve a la configuración persistida del firmware antes de liberar el bucle.
            aplicar(camara, CONFIGURACIONES[0])
            api.post("/audio-servidor", json={"activado": True})
            api.post("/modo-automatico", json={"activar": True, "camara_url": args.camara})

    args.salida.mkdir(parents=True, exist_ok=True)
    destino = args.salida / time.strftime("barrido_camara_%Y%m%d_%H%M%S.csv")
    with destino.open("w", encoding="utf-8-sig", newline="") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=CAMPOS, delimiter=";")
        escritor.writeheader()
        escritor.writerows(filas)

    print(f"\nCSV: {destino}")
    for configuracion in CONFIGURACIONES:
        resumen(
            configuracion[0],
            [f for f in filas if f["configuracion"] == configuracion[0]],
        )


if __name__ == "__main__":
    main()
