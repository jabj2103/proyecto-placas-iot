"""Resume los CSV de metricas-auto para diagnosticar el muestreo por paso.

Uso:
    python work/analizar_metricas.py resultados/locales/evidencias_opalina/metricas-auto-*.csv

Agrupa los fotogramas analizados en "pasos" cuando separa mas de 2 s entre
intentos, y muestra cuantos cuadros se alcanzaron a capturar y decidir.
"""
from __future__ import annotations

import argparse
import csv
import glob
import statistics
from collections import Counter
from datetime import datetime
from pathlib import Path

CAMPOS = (
    "jpeg_ms", "deteccion_ms", "lectura_ms", "procesamiento_ms",
    "guardado_ms", "mqtt_ms", "ciclo_ms", "intervalo_intentos_ms",
)


def numeros(filas: list[dict], campo: str) -> list[float]:
    return [float(f[campo]) for f in filas if f.get(campo) not in (None, "")]


def resumen(filas: list[dict]) -> None:
    print(f"  filas: {len(filas)} | estados: {dict(Counter(f.get('estado') for f in filas))}")
    analizadas = [f for f in filas if f.get("estado") == "analizado"]
    if analizadas:
        print(f"  decisiones: {dict(Counter(f.get('decision') for f in analizadas))}")
        con_cajas = [f for f in analizadas if float(f.get("cajas") or 0) > 0]
        print(f"  con cajas: {len(con_cajas)}/{len(analizadas)}")
    for campo in CAMPOS:
        valores = sorted(numeros(filas, campo))
        if not valores:
            continue
        p90 = valores[min(len(valores) - 1, int(len(valores) * 0.9))]
        print(f"  {campo:>22}: mediana {statistics.median(valores):7.1f} | p90 {p90:7.1f} | max {valores[-1]:7.1f}")
    fallos_mqtt = sum(f.get("mqtt_ok") == "False" for f in filas)
    if fallos_mqtt:
        print(f"  AVISO: {fallos_mqtt} publicaciones fallidas")


def pasos(filas: list[dict], umbral_s: float = 2.0) -> None:
    analizadas = [f for f in filas if f.get("estado") == "analizado" and f.get("hora_inicio")]
    grupos: list[list[dict]] = []
    for fila in analizadas:
        if not grupos:
            grupos.append([fila])
            continue
        actual = datetime.fromisoformat(fila["hora_inicio"])
        anterior = datetime.fromisoformat(grupos[-1][-1]["hora_inicio"])
        if (actual - anterior).total_seconds() > umbral_s:
            grupos.append([fila])
        else:
            grupos[-1].append(fila)

    print(f"\nPasos detectados (hueco > {umbral_s:g} s): {len(grupos)}")
    for i, grupo in enumerate(grupos[:20], 1):
        decisiones = Counter(f.get("decision") for f in grupo)
        con_cajas = sum(float(f.get("cajas") or 0) > 0 for f in grupo)
        ciclos = sorted(numeros(grupo, "ciclo_ms"))
        mediana = statistics.median(ciclos) if ciclos else 0
        print(
            f"  paso {i:>2}: {len(grupo):>3} cuadros | con cajas {con_cajas:>3} | "
            f"decisiones {dict(decisiones)} | ciclo mediano {mediana:6.1f} ms "
            f"(~{1000 / mediana:.1f} fps)" if mediana else f"  paso {i:>2}: sin ciclos"
        )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("csv", nargs="*", help="CSV de metricas-auto; si no se dan, busca en resultados/locales")
    ap.add_argument("--pasos-s", type=float, default=2.0)
    args = ap.parse_args()

    rutas = [Path(p) for p in args.csv]
    if not rutas:
        rutas = [Path(p) for p in glob.glob("resultados/locales/**/metricas-auto-*.csv", recursive=True)]
    if not rutas:
        raise SystemExit("No se encontraron CSV de metricas-auto.")

    for ruta in sorted(rutas):
        with ruta.open(encoding="utf-8-sig", newline="") as entrada:
            filas = list(csv.DictReader(entrada, delimiter=";"))
        print(f"\n=== {ruta} ===")
        resumen(filas)
        pasos(filas, args.pasos_s)


if __name__ == "__main__":
    main()
