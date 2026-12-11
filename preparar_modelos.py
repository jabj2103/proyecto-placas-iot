"""Descarga el detector, el lector OCR y la voz Piper desde sus fuentes originales."""

from pathlib import Path

from fast_plate_ocr.inference.hub import download_model
from huggingface_hub import hf_hub_download
from huggingface_hub.errors import LocalEntryNotFoundError


def main():
    repositorio = "Koushim/yolov8-license-plate-detection"
    try:
        detector = hf_hub_download(repositorio, "best.pt", local_files_only=True)
    except LocalEntryNotFoundError:
        detector = hf_hub_download(repositorio, "best.pt")
    print(f"Detector disponible en la caché de Hugging Face: {detector}")

    carpeta = Path(__file__).resolve().parent / "work" / "ocr_comparacion" / "modelos" / "fastplate"
    archivos = ("cct_s_v2_global.onnx", "cct_s_v2_global_plate_config.yaml")
    if not all((carpeta / nombre).is_file() for nombre in archivos):
        carpeta.mkdir(parents=True, exist_ok=True)
        download_model("cct-s-v2-global-model", save_directory=carpeta)
    print(f"FastPlateOCR disponible en: {carpeta}")

    carpeta_voz = Path(__file__).resolve().parent / "outputs" / "modelos" / "piper"
    archivos_voz = ("es_MX-claude-high.onnx", "es_MX-claude-high.onnx.json")
    if all((carpeta_voz / nombre).is_file() for nombre in archivos_voz):
        print(f"Voz Piper disponible en: {carpeta_voz}")
    else:
        try:
            from piper_tts.download_voices import download_voice
        except ImportError:
            print("piper-tts no está instalado; se omite la voz neural (instala requirements.txt para obtenerla).")
        else:
            carpeta_voz.mkdir(parents=True, exist_ok=True)
            download_voice("es_MX-claude-high", carpeta_voz)
            print(f"Voz Piper disponible en: {carpeta_voz}")


if __name__ == "__main__":
    main()
