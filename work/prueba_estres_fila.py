"""Prueba de estrés de una fila de 10 vehículos separados por 1 metro.

La cadencia la marca el propio sistema: cada vehículo se procesa apenas termina
el anterior, sin esperas artificiales. Se miden dos escenarios:

1. Cámara real: 10 GET /capture + POST /capturas. Da el costo real de adquirir
   el JPEG y la decisión sobre lo que haya frente a la cámara en ese momento.
2. Replay controlado: 10 JPEG del bloque controlado con matrícula conocida.
   Da la precisión real del OCR (exacta / incorrecta / inconclusa) y el costo
   de la API sin la variación de la cámara.

El objetivo es que el ciclo por vehículo no supere 2 s. Con 1 m de separación,
2 s por vehículo equivalen a 0,5 m/s (1,8 km/h).

Uso:
    python work/prueba_estres_fila.py

El CSV queda en resultados/locales/, ignorado por Git.
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import time
from pathlib import Path

import httpx

RAIZ = Path(__file__).resolve().parent.parent
BLOQUE = RAIZ / "resultados" / "bloque_controlado"
MANIFIESTO = BLOQUE / "referencias_60.csv"
EVIDENCIAS = BLOQUE / "evidencias_controlado"
REGISTROS = BLOQUE / "Protocolo_pruebas_placas_luz_fija_capturas.registros"
SALIDA = RAIZ / "resultados" / "locales"

CAMPOS = [
    "escenario", "vehiculo", "referencia", "captura_id", "jpeg_ms", "api_ms",
    "ciclo_ms", "deteccion_ms", "lectura_ms", "placa_leida", "decision",
    "confianza_ocr", "lectura", "dentro_objetivo", "http", "detalle",
]


def jpeg_valido(contenido: bytes) -> bool:
    return len(contenido) > 100 and contenido.startswith(b"\xff\xd8\xff") and contenido.endswith(b"\xff\xd9")


def cargar_referencias(cantidad: int) -> list[dict]:
    with MANIFIESTO.open(encoding="utf-8-sig", newline="") as archivo:
        filas = [f for f in csv.DictReader(archivo, delimiter=";") if f["vista"] == "original"]
    filas.sort(key=lambda f: f["caso"])
    casos = []
    for fila in filas[:cantidad]:
        datos = json.loads((REGISTROS / f'{fila["caso"]}.json').read_text(encoding="utf-8-sig"))["datos"]
        jpeg = (EVIDENCIAS / datos["evidencia"]["carpeta"] / "original.jpg").read_bytes()
        if not jpeg_valido(jpeg):
            raise ValueError(f'{fila["caso"]}: JPEG de referencia inválido.')
        casos.append({**fila, "jpeg": jpeg})
    return casos


def enviar(cliente: httpx.Client, captura_id: str, jpeg: bytes) -> tuple[httpx.Response, float]:
    inicio = time.perf_counter()
    respuesta = cliente.post(
        "/capturas",
        params={"captura_id": captura_id},
        content=jpeg,
        headers={"Content-Type": "image/jpeg"},
    )
    return respuesta, (time.perf_counter() - inicio) * 1000


def evaluar(referencia: str | None, datos: dict) -> str:
    if not referencia:
        return "sin referencia"
    if datos.get("decision") == "NO CONCLUYENTE":
        return "INCONCLUSA"
    return "EXACTA" if datos.get("placa") == referencia else "INCORRECTA"


def resumen(filas: list[dict], titulo: str) -> None:
    print(f"\n=== {titulo} ===")
    for campo in ("jpeg_ms", "api_ms", "ciclo_ms"):
        valores = sorted(float(f[campo]) for f in filas if f.get(campo) not in (None, ""))
        if not valores:
            print(f"{campo:>10}: sin datos")
            continue
        p90 = valores[min(len(valores) - 1, int(len(valores) * 0.9))]
        print(
            f"{campo:>10}: mediana {statistics.median(valores):7.0f} ms | "
            f"media {statistics.mean(valores):7.0f} ms | p90 {p90:7.0f} ms | max {valores[-1]:7.0f} ms"
        )
    dentro = sum(f["dentro_objetivo"] == "si" for f in filas)
    print(f"dentro de 2 s: {dentro}/{len(filas)}")
    conteo: dict[str, int] = {}
    for fila in filas:
        conteo[fila["lectura"]] = conteo.get(fila["lectura"], 0) + 1
    print("lecturas:", ", ".join(f"{k}={v}" for k, v in sorted(conteo.items())))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--camara", default="http://192.168.1.20")
    ap.add_argument("--vehiculos", type=int, default=10)
    ap.add_argument("--separacion-m", type=float, default=1.0)
    ap.add_argument("--objetivo-s", type=float, default=2.0)
    ap.add_argument("--salida", type=Path, default=SALIDA)
    args = ap.parse_args()
    objetivo_ms = args.objetivo_s * 1000

    casos = cargar_referencias(args.vehiculos)
    filas: list[dict] = []
    with httpx.Client(base_url=args.api, timeout=httpx.Timeout(60.0), trust_env=False) as api, \
         httpx.Client(base_url=args.camara, timeout=httpx.Timeout(45.0), trust_env=False) as camara:
        # La prueba no debe competir con el bucle automático ni anunciar 10 eventos por voz.
        api.post("/modo-automatico", json={"activar": False})
        api.post("/audio-servidor", json={"activado": False})
        try:
            # Escenario 1: adquisición real + decidir sobre esa misma imagen.
            for indice in range(1, args.vehiculos + 1):
                inicio_ciclo = time.perf_counter()
                inicio = time.perf_counter()
                try:
                    captura = camara.get("/capture")
                    jpeg_ms = (time.perf_counter() - inicio) * 1000
                    if captura.status_code != 200 or not jpeg_valido(captura.content):
                        raise ValueError(f"JPEG incompleto: HTTP {captura.status_code}, {len(captura.content)} B")
                except Exception as error:
                    filas.append({
                        "escenario": "camara_real", "vehiculo": indice, "referencia": None,
                        "captura_id": f"estres-cam-{indice:02d}", "jpeg_ms": round((time.perf_counter() - inicio) * 1000),
                        "api_ms": None, "ciclo_ms": None, "deteccion_ms": None, "lectura_ms": None,
                        "placa_leida": None, "decision": "error_camara", "confianza_ocr": None,
                        "lectura": "sin captura", "dentro_objetivo": "no", "http": 0,
                        "detalle": str(error)[:160],
                    })
                    continue

                captura_id = f"estres-cam-{indice:02d}"
                respuesta, api_ms = enviar(api, captura_id, captura.content)
                ciclo_ms = (time.perf_counter() - inicio_ciclo) * 1000
                if respuesta.status_code == 200:
                    dato = respuesta.json()
                    detalle = ""
                else:
                    dato, detalle = {}, respuesta.text[:160]
                filas.append({
                    "escenario": "camara_real", "vehiculo": indice, "referencia": None,
                    "captura_id": captura_id, "jpeg_ms": round(jpeg_ms), "api_ms": round(api_ms),
                    "ciclo_ms": round(ciclo_ms), "deteccion_ms": dato.get("deteccion_ms"),
                    "lectura_ms": dato.get("lectura_ms"), "placa_leida": dato.get("placa"),
                    "decision": dato.get("decision", f"HTTP {respuesta.status_code}"),
                    "confianza_ocr": dato.get("confianza_ocr"), "lectura": evaluar(None, dato),
                    "dentro_objetivo": "si" if ciclo_ms <= objetivo_ms else "no",
                    "http": respuesta.status_code, "detalle": detalle,
                })

            # Escenario 2: replay controlado, sin espera artificial entre vehículos.
            for indice, caso in enumerate(casos, 1):
                inicio_ciclo = time.perf_counter()
                captura_id = f"estres-replay-{indice:02d}-{caso['caso']}"
                respuesta, api_ms = enviar(api, captura_id, caso["jpeg"])
                ciclo_ms = (time.perf_counter() - inicio_ciclo) * 1000
                if respuesta.status_code == 200:
                    dato = respuesta.json()
                    detalle = ""
                else:
                    dato, detalle = {}, respuesta.text[:160]
                filas.append({
                    "escenario": "replay_controlado", "vehiculo": indice,
                    "referencia": caso["referencia"], "captura_id": captura_id,
                    "jpeg_ms": None, "api_ms": round(api_ms), "ciclo_ms": round(ciclo_ms),
                    "deteccion_ms": dato.get("deteccion_ms"), "lectura_ms": dato.get("lectura_ms"),
                    "placa_leida": dato.get("placa"),
                    "decision": dato.get("decision", f"HTTP {respuesta.status_code}"),
                    "confianza_ocr": dato.get("confianza_ocr"),
                    "lectura": evaluar(caso["referencia"], dato),
                    "dentro_objetivo": "si" if ciclo_ms <= objetivo_ms else "no",
                    "http": respuesta.status_code, "detalle": detalle,
                })
        finally:
            api.post("/audio-servidor", json={"activado": True})
            api.post("/modo-automatico", json={"activar": True, "camara_url": args.camara})

    args.salida.mkdir(parents=True, exist_ok=True)
    destino = args.salida / time.strftime("estres_fila_%Y%m%d_%H%M%S.csv")
    with destino.open("w", encoding="utf-8-sig", newline="") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=CAMPOS, delimiter=";")
        escritor.writeheader()
        escritor.writerows(filas)

    print(f"CSV: {destino}")
    resumen([f for f in filas if f["escenario"] == "camara_real"], "Cámara real (JPEG + API)")
    resumen([f for f in filas if f["escenario"] == "replay_controlado"], "Replay controlado (API)")

    jpegs = [f["jpeg_ms"] for f in filas if f["escenario"] == "camara_real" and f["jpeg_ms"]]
    apis = [f["api_ms"] for f in filas if f["escenario"] == "replay_controlado" and f["api_ms"]]
    if jpegs and apis:
        mediana_total = statistics.median(jpegs) + statistics.median(apis)
        velocidad = args.separacion_m / (mediana_total / 1000)
        print(
            f"\nProyección cámara + OCR: {mediana_total:.0f} ms/vehículo | "
            f"{3600 / (mediana_total / 1000):.0f} veh/h | "
            f"{velocidad:.2f} m/s ({velocidad * 3.6:.1f} km/h) con {args.separacion_m} m de separación"
        )
        print("Cumple el objetivo de 2 s:", "sí" if mediana_total <= objetivo_ms else "no")


if __name__ == "__main__":
    main()
