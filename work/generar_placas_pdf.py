"""Genera patrones de placas para imprimir: 2 por hoja de 8,5 x 13 pulgadas."""
import sqlite3
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

RAIZ = Path(__file__).resolve().parent.parent
SALIDA = RAIZ / 'outputs' / 'Patrones_placas_2_por_hoja.pdf'
DPI = 150
ANCHO, ALTO = round(8.5 * DPI), round(13 * DPI)
AMARILLO = (244, 189, 66)
OSCURO = (21, 23, 26)
BORDE = (172, 136, 54)
GRIS = (70, 76, 82)
FUENTE = '/usr/share/fonts/open-sans/OpenSans-Bold.ttf'

PAREJAS = [
    ('VFK362', 'Automóvil', 'KVB46H', 'Motocicleta'),
    ('TME584', 'Automóvil', 'BRS52M', 'Motocicleta'),
    ('GXA795', 'Automóvil', 'ZTP68D', 'Motocicleta'),
    ('RCP247', 'Automóvil', 'HGF37N', 'Motocicleta'),
    ('HNW638', 'Automóvil', 'CXM24A', 'Motocicleta'),
    ('DQL519', 'Automóvil', 'WQL65R', 'Motocicleta'),
]

with sqlite3.connect(RAIZ / 'resultados' / 'bloque_controlado' / 'placas_controlado.db') as bd:
    registradas = {fila[0] for fila in bd.execute('SELECT placa FROM placas')}


def ajustar_texto(dibujo, texto, max_ancho, tamano_inicial=190):
    tamano = tamano_inicial
    while tamano > 20:
        fuente = ImageFont.truetype(FUENTE, tamano)
        caja = dibujo.textbbox((0, 0), texto, font=fuente)
        if caja[2] - caja[0] <= max_ancho:
            return fuente
        tamano -= 4
    return ImageFont.truetype(FUENTE, 20)


def dibujar_placa(placa, escala=2):
    ancho, alto = 1080 * escala, 340 * escala
    imagen = Image.new('RGB', (ancho, alto), 'white')
    d = ImageDraw.Draw(imagen)
    borde = 18 * escala
    d.rounded_rectangle((0, 0, ancho - 1, alto - 1), radius=24 * escala,
                        fill=BORDE, outline=BORDE, width=2 * escala)
    d.rounded_rectangle((borde, borde, ancho - borde - 1, alto - borde - 1),
                        radius=14 * escala, fill=AMARILLO, outline=OSCURO, width=4 * escala)
    d.ellipse((70 * escala, 42 * escala, 84 * escala, 56 * escala), fill=(41, 40, 34))
    d.ellipse((ancho - 84 * escala, 42 * escala, ancho - 70 * escala, 56 * escala), fill=(41, 40, 34))

    texto = f'{placa[:3]}·{placa[3:]}'
    fuente = ajustar_texto(d, texto, int(ancho * 0.84))
    caja = d.textbbox((0, 0), texto, font=fuente)
    d.text(((ancho - (caja[2] - caja[0])) / 2 - caja[0], alto * 0.27 - caja[1]),
           texto, font=fuente, fill=OSCURO)

    fuente_pequena = ImageFont.truetype(FUENTE, 30 * escala)
    ensayo = 'E N S A Y O'
    caja = d.textbbox((0, 0), ensayo, font=fuente_pequena)
    d.text(((ancho - (caja[2] - caja[0])) / 2 - caja[0], alto * 0.76 - caja[1]),
           ensayo, font=fuente_pequena, fill=OSCURO)
    if escala == 2:
        imagen = imagen.resize((ancho // 2, alto // 2), Image.Resampling.LANCZOS)
    return imagen


def etiqueta(placa, tipo):
    estado = 'REGISTRADA' if placa in registradas else 'NO REGISTRADA'
    return f'{placa} · {tipo} · {estado}'


paginas = []
for numero, (p1, t1, p2, t2) in enumerate(PAREJAS, 1):
    pagina = Image.new('RGB', (ANCHO, ALTO), 'white')
    d = ImageDraw.Draw(pagina)
    cabecera = ImageFont.truetype(FUENTE, 30)
    d.text((70, 55), f'Patrones sintéticos · hoja {numero} de {len(PAREJAS)} · 2 placas por hoja',
           font=cabecera, fill=GRIS)
    for placa, tipo, y in ((p1, t1, 260), (p2, t2, 1080)):
        pagina.paste(dibujar_placa(placa), ((ANCHO - 1080) // 2, y))
        d.text(((ANCHO - 1080) // 2, y + 370), etiqueta(placa, tipo), font=cabecera, fill=OSCURO)
    paginas.append(pagina)

paginas[0].save(SALIDA, 'PDF', resolution=DPI, save_all=True, append_images=paginas[1:])
print(f'{SALIDA} · {len(paginas)} hojas · {ANCHO}x{ALTO} px a {DPI} dpi')
