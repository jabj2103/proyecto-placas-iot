"""Compara la llegada de JPEG por /capture y /stream en la ESP32-CAM."""

import re
import sys
from ipaddress import IPv4Address
from statistics import median
from time import monotonic

import httpx


CABECERA = re.compile(rb"Content-Length: (\d+)\r\nX-Timestamp: ([\d.]+)\r\n\r\n")
MAX_JPEG_BYTES = 5 * 1024 * 1024
SEGUNDOS = 20


def leer_stream(cliente, url, limite):
    with cliente.stream("GET", url) as respuesta:
        respuesta.raise_for_status()
        bufer = bytearray()
        for bloque in respuesta.iter_bytes():
            bufer.extend(bloque)
            while cabecera := CABECERA.search(bufer):
                tamano = int(cabecera[1])
                if tamano < 2 or tamano > MAX_JPEG_BYTES:
                    raise ValueError("El stream indico un tamano de JPEG invalido.")
                fin = cabecera.end() + tamano
                if fin > len(bufer):
                    break
                if bufer[cabecera.end():cabecera.end() + 2] != b"\xff\xd8":
                    raise ValueError("El stream entrego una parte que no empieza como JPEG.")
                yield cabecera[2].decode("ascii")
                del bufer[:fin]
            if monotonic() >= limite:
                return
            if len(bufer) > MAX_JPEG_BYTES + 8192:
                raise ValueError("No se encontro una cabecera JPEG valida en el stream.")
        raise ValueError("El stream se cerro antes de completar la medicion.")


def leer_capturas(cliente, url, limite):
    while monotonic() < limite:
        respuesta = cliente.get(url, headers={"Cache-Control": "no-cache"})
        respuesta.raise_for_status()
        if not respuesta.content.startswith(b"\xff\xd8"):
            raise ValueError("La respuesta de /capture no es un JPEG.")
        yield respuesta.headers.get("X-Timestamp")


def medir(modo, url, leer, segundos=SEGUNDOS):
    print(f"Midiendo /{modo} durante {segundos} segundos...", flush=True)
    inicio = monotonic()
    limite = inicio + segundos
    llegadas = []
    vistos = set()
    completa = True
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as cliente:
            for marca in leer(cliente, url, limite):
                instante = monotonic()
                if instante >= limite:
                    break
                if marca is None or marca not in vistos:
                    vistos.add(marca)
                    llegadas.append(instante)
    except (httpx.HTTPError, ValueError) as error:
        completa = False
        print(f"  Prueba interrumpida: {error}")

    duracion = min(monotonic() - inicio, segundos)
    huecos = [b - a for a, b in zip(llegadas, llegadas[1:])]
    print(f"/{modo}: {len(llegadas)} JPEG distintos en {duracion:.1f} s | {len(llegadas) / duracion:.2f} fotos/s")
    if huecos:
        print(f"  Separacion mediana: {median(huecos):.2f} s | maximo: {max(huecos):.2f} s")
    return completa and bool(llegadas)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Indica la IP de la ESP32-CAM sin http://.")
    try:
        ip = IPv4Address(sys.argv[1])
    except ValueError:
        sys.exit("La direccion debe ser una IPv4, por ejemplo 192.168.1.50.")
    captura = medir("capture", f"http://{ip}/capture", leer_capturas)
    stream = medir("stream", f"http://{ip}:81/stream", leer_stream)
    if not captura or not stream:
        sys.exit("Comprueba la conexion y repite la prueba antes de comparar.")
