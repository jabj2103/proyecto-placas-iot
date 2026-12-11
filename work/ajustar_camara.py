"""Ajusta la cámara y mide el tiempo de /capture sin pasar por la API.

Uso:
    python work/ajustar_camara.py --camara http://192.168.1.24 --aec 0 --aec-value 20 --medir 8

Los valores por defecto buscan una exposición corta y fija: conviene usarlos
con iluminación artificial constante en el punto de lectura.
"""
from __future__ import annotations

import argparse
import statistics
import time
from urllib.parse import urlencode

import httpx


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--camara", default="http://192.168.1.24")
    # Ojo: el enum creció en el core 3.3.12 (HD ya no es 11 sino 13).
    ap.add_argument("--framesize", type=int, default=14, help="13 = HD 1280x720, 14 = SXGA 1280x1024")
    ap.add_argument("--quality", type=int, default=10)
    ap.add_argument("--aec", type=int, choices=(0, 1), default=0, help="0 = exposición manual")
    ap.add_argument("--agc", type=int, choices=(0, 1), default=0)
    ap.add_argument("--aec-value", type=int, default=20, help="exposición manual (más bajo = más corta)")
    ap.add_argument("--medir", type=int, default=0, help="número de capturas a cronometrar")
    ap.add_argument("--timeout", type=float, default=30.0)
    args = ap.parse_args()

    parametros = {
        "framesize": args.framesize,
        "quality": args.quality,
        "aec": args.aec,
        "agc": args.agc,
        "aec_value": args.aec_value,
    }
    with httpx.Client(base_url=args.camara, timeout=args.timeout, trust_env=False) as cliente:
        for variable, valor in parametros.items():
            cliente.get("/control", params={variable: valor})
        estado = cliente.get("/status").json()
        claves = ("framesize", "quality", "aec", "agc", "aec_value", "aec2")
        print("Estado:", {clave: estado.get(clave) for clave in claves})
        if args.medir:
            tiempos = []
            for _ in range(args.medir):
                inicio = time.perf_counter()
                respuesta = cliente.get("/capture")
                tiempos.append((time.perf_counter() - inicio) * 1000)
                if respuesta.status_code != 200:
                    print("HTTP", respuesta.status_code)
            ordenados = sorted(tiempos)
            p90 = ordenados[min(len(ordenados) - 1, int(len(ordenados) * 0.9))]
            print(
                f"/capture: n={len(tiempos)} mediana={statistics.median(tiempos):.0f} ms "
                f"p90={p90:.0f} ms min={ordenados[0]:.0f} ms max={ordenados[-1]:.0f} ms"
            )


if __name__ == "__main__":
    main()
