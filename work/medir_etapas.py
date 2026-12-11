"""Replay de las 60 capturas para medir el costo de cada etapa de la API.

Uso (con la API, Mosquitto y los modelos ya arrancados en el portátil):

    python work/medir_etapas.py --api http://127.0.0.1:8000

Envía los JPEG originales de `resultados/bloque_controlado/evidencias_controlado`
a `POST /capturas` y escribe un CSV con `procesamiento_ms`, `deteccion_ms` y
`lectura_ms`. El CSV queda en `resultados/locales/`, ignorado por Git.
"""
from __future__ import annotations

import argparse
import csv
import statistics
from pathlib import Path

import httpx

RAIZ = Path(__file__).resolve().parent.parent
EVIDENCIAS = RAIZ / "resultados" / "bloque_controlado" / "evidencias_controlado"
CAMPOS = ("procesamiento_ms", "deteccion_ms", "lectura_ms")


def reunir_fotos(limite: int) -> list[tuple[str, Path]]:
    fotos = []
    for carpeta in sorted(EVIDENCIAS.iterdir()):
        original = carpeta / "original.jpg"
        if carpeta.is_dir() and original.is_file():
            fotos.append((carpeta.name, original))
        if len(fotos) >= limite:
            break
    return fotos


def resumir(filas: list[dict]) -> None:
    print(f"\n{len(filas)} capturas analizadas")
    for campo in CAMPOS:
        valores = sorted(float(f[campo]) for f in filas if f.get(campo) not in (None, ""))
        if not valores:
            print(f"{campo:>18}: sin datos")
            continue
        p90 = valores[min(len(valores) - 1, int(len(valores) * 0.9))]
        print(
            f"{campo:>18}: mediana {statistics.median(valores):7.1f} ms | "
            f"media {statistics.mean(valores):7.1f} ms | p90 {p90:7.1f} ms"
        )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default="http://127.0.0.1:8000", help="URL base de la API de placas")
    ap.add_argument("--limite", type=int, default=60, help="cantidad máxima de capturas")
    ap.add_argument("--salida", type=Path, default=RAIZ / "resultados" / "locales" / "medicion_etapas.csv")
    args = ap.parse_args()

    fotos = reunir_fotos(args.limite)
    if not fotos:
        raise SystemExit(f"No hay JPEG en {EVIDENCIAS}")

    filas = []
    with httpx.Client(base_url=args.api, timeout=30.0, trust_env=False) as cliente:
        for captura_id, ruta in fotos:
            with ruta.open("rb") as archivo:
                respuesta = cliente.post(
                    "/capturas",
                    params={"captura_id": captura_id},
                    content=archivo.read(),
                    headers={"Content-Type": "image/jpeg"},
                )
            if respuesta.status_code != 200:
                print(f"{captura_id}: HTTP {respuesta.status_code} {respuesta.text[:120]}")
                continue
            datos = respuesta.json()
            filas.append({"captura_id": captura_id, "decision": datos.get("decision"), **{c: datos.get(c) for c in CAMPOS}})

    if not filas:
        raise SystemExit("La API no devolvió ninguna medición.")

    args.salida.parent.mkdir(parents=True, exist_ok=True)
    with args.salida.open("w", encoding="utf-8-sig", newline="") as salida:
        escritor = csv.DictWriter(salida, fieldnames=["captura_id", "decision", *CAMPOS], delimiter=";")
        escritor.writeheader()
        escritor.writerows(filas)
    print(f"CSV: {args.salida}")
    resumir(filas)


if __name__ == "__main__":
    main()
