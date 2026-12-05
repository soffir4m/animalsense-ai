"""Validación de imágenes originales y exportación del formato YOLO."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable, Iterable, Mapping
from hashlib import sha256
from io import BytesIO, StringIO
from typing import Any
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from PIL import Image

from app.repositorio import ErrorWeb


CLASES = {"dog": "Perro", "cat": "Gato"}
COORDENADAS = ("x_min", "y_min", "x_max", "y_max")
MAX_OBJETOS = 50
MAX_BYTES_EXPORTACION = 24 * 1024 * 1024
Fila = dict[str, Any]


def clase_objetivo(texto: str) -> str | None:
    texto = texto.strip().casefold()
    if texto in ("dog", "perro", "canis lupus familiaris", "canis familiaris"):
        return "dog"
    if texto in ("cat", "gato", "felis catus", "felis silvestris catus"):
        return "cat"
    return None


def original_admitido(captura: Mapping[str, Any]) -> bool:
    return captura.get("presencia_humana_detectada") is False and bool(captura.get("ruta_original"))


def identificar_png(imagen: bytes, captura: Mapping[str, Any]) -> tuple[int, int, str]:
    """Comprueba el PNG y vincula una validación a sus bytes exactos."""
    if not original_admitido(captura) or len(imagen) > 5_000_000:
        raise ErrorWeb("evidencia", "La captura original no cumple las condiciones de privacidad o tamaño.")
    try:
        with Image.open(BytesIO(imagen), formats=["PNG"]) as png:
            ancho, alto = png.size
            if ancho * alto > 32_000_000:
                raise ErrorWeb("evidencia", "La resolución del original supera el límite de validación.")
            png.verify()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise ErrorWeb("evidencia", "El archivo original no es un PNG íntegro.") from None
    if any(captura.get(c) not in (None, v) for c, v in (("ancho", ancho), ("alto", alto))):
        raise ErrorWeb("evidencia", "Las dimensiones del original difieren de sus metadatos.")
    return ancho, alto, sha256(imagen).hexdigest()


def contexto(
    eventos: Iterable[Fila], revisiones_por_evento: Mapping[str, list[Fila]],
) -> tuple[dict[str, str | None], dict[str, str]]:
    """Identifica las revisiones vigentes y los eventos objetivo que requieren una caja."""
    referencias: dict[str, str | None] = {}
    requeridos: dict[str, str] = {}
    for evento in eventos:
        uuid = evento["id_evento"]
        historial = revisiones_por_evento.get(uuid, [])
        revision = historial[0] if historial else None
        referencias[uuid] = revision["id_revision"] if revision else None
        if revision and revision["resultado_validacion"] != "falso_positivo":
            clase = clase_objetivo(revision["especie_corregida"] or evento["especie_predominante"])
            if clase:
                requeridos[uuid] = clase
    return referencias, requeridos


def validar_objetos(
    objetos: list[Fila], ancho: int, alto: int, negativa: bool, requeridos: Mapping[str, str],
) -> None:
    """Valida geometría, cobertura de eventos revisados y negativos explícitos."""
    if type(ancho) is not int or type(alto) is not int or min(ancho, alto) <= 0:
        raise ErrorWeb("anotacion", "El original requiere dimensiones válidas.")
    if not isinstance(objetos, list) or len(objetos) > MAX_OBJETOS or type(negativa) is not bool:
        raise ErrorWeb("anotacion", "La lista de anotaciones no es válida.")
    if negativa:
        if objetos or requeridos:
            raise ErrorWeb("anotacion", "Una imagen negativa no puede tener cajas ni eventos objetivo confirmados.")
        return
    if not objetos:
        raise ErrorWeb("anotacion", "Dibuja al menos una caja o declara explícitamente una imagen negativa.")
    vistos = set()
    vinculados = set()
    for objeto in objetos:
        if not isinstance(objeto, dict) or objeto.get("clase") not in CLASES:
            raise ErrorWeb("anotacion", "Cada caja requiere una especie objetivo.")
        caja = tuple(objeto.get(campo) for campo in COORDENADAS)
        if any(type(v) is not int for v in caja):
            raise ErrorWeb("anotacion", "Las coordenadas deben ser píxeles enteros.")
        x1, y1, x2, y2 = caja
        if not (0 <= x1 < x2 <= ancho and 0 <= y1 < y2 <= alto):
            raise ErrorWeb("anotacion", "La caja debe tener área positiva y quedar dentro de la imagen.")
        if caja in vistos:
            raise ErrorWeb("anotacion", "Dos objetos tienen exactamente la misma caja.")
        vistos.add(caja)
        enlaces = objeto.get("eventos")
        if not isinstance(enlaces, list) or any(not isinstance(e, str) for e in enlaces):
            raise ErrorWeb("anotacion", "La asociación de la caja con eventos no es válida.")
        for evento in enlaces:
            if evento in vinculados or requeridos.get(evento) != objeto["clase"]:
                raise ErrorWeb("anotacion", "Cada evento objetivo debe corresponder a una sola caja de su especie revisada.")
            vinculados.add(evento)
    if set(requeridos) != vinculados:
        raise ErrorWeb("anotacion", "Vincula cada evento objetivo revisado con la caja del animal que le corresponde.")


def datos_validacion(
    objetos: list[Fila], png: tuple[int, int, str], negativa: bool, contexto_actual: dict[str, str | None],
    requeridos: dict[str, str], *, privacidad: bool, cobertura: bool,
) -> Fila:
    if not any(contexto_actual.values()):
        raise ErrorWeb("anotacion", "La captura requiere al menos un evento con revisión humana.")
    if privacidad is not True or cobertura is not True:
        raise ErrorWeb("anotacion", "Confirma privacidad y cobertura completa antes de guardar.")
    ancho, alto, huella = png
    validar_objetos(objetos, ancho, alto, negativa, requeridos)
    return {"estado": "validada", "ancho": ancho, "alto": alto, "sha256_original": huella,
            "negativa": negativa, "objetos": objetos, "contexto_revisiones": contexto_actual,
            "privacidad_revisada": True, "cobertura_completa": True}


def retirada() -> Fila:
    return {"estado": "retirada", "ancho": None, "alto": None, "sha256_original": None,
            "negativa": False, "objetos": [], "contexto_revisiones": {},
            "privacidad_revisada": False, "cobertura_completa": False}


def estado_captura(captura: Fila, validacion: Fila | None, referencias: dict, requeridos: dict) -> str:
    if not original_admitido(captura):
        return "Excluida por privacidad o sin original"
    if validacion and validacion["estado"] == "retirada":
        return "Validación retirada"
    if not any(referencias.values()):
        return "Sin revisión humana"
    if validacion is None:
        return "Pendiente de anotación"
    if (validacion["contexto_revisiones"] != referencias
            or validacion.get("id_captura") != captura.get("id_captura")
            or not re.fullmatch(r"[0-9a-f]{64}", validacion.get("sha256_original") or "")):
        return "Pendiente de revalidación"
    try:
        datos_validacion(validacion["objetos"], (validacion["ancho"], validacion["alto"], validacion["sha256_original"]),
                         validacion["negativa"], referencias, requeridos,
                         privacidad=validacion["privacidad_revisada"], cobertura=validacion["cobertura_completa"])
    except ErrorWeb:
        return "Pendiente de revalidación"
    return "Apta para exportación"


def caja_yolo(objeto: Fila, ancho: int, alto: int) -> tuple[int, float, float, float, float]:
    x1, y1, x2, y2 = (objeto[campo] for campo in COORDENADAS)
    return list(CLASES).index(objeto["clase"]), (x1 + x2) / (2 * ancho), (y1 + y2) / (2 * alto), (x2 - x1) / ancho, (y2 - y1) / alto


def exportar_zip(
    entradas: Iterable[tuple[Fila, Fila | None, dict, dict]], descargar: Callable[[Fila, str], bytes],
) -> tuple[bytes, int]:
    """Genera un conjunto sin división experimental y comprueba nuevamente sus originales."""
    buffer = BytesIO()
    huellas: dict[str, tuple[str, str]] = {}
    capturas_vistas = set()
    manifiesto = StringIO(newline="")
    escritor = csv.writer(manifiesto)
    escritor.writerow(["id_captura", "id_validacion", "dispositivo", "fecha_observacion",
                         "imagen", "etiquetas", "sha256_original", "negativa", "objetos",
                         "clases", "eventos_y_revisiones", "anotaciones", "procedencia"])
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as zip_file:
        for captura, validacion, referencias, requeridos in entradas:
            uid = UUID(captura["id_captura"]).hex
            if uid in capturas_vistas:
                continue
            if validacion is None or estado_captura(captura, validacion, referencias, requeridos) != "Apta para exportación":
                raise ErrorWeb("anotacion", "Una de las capturas seleccionadas ya no está apta. Actualiza el panel.")
            imagen = descargar(captura, "original")
            ancho, alto, huella = identificar_png(imagen, captura)
            if (ancho, alto, huella) != (validacion["ancho"], validacion["alto"], validacion["sha256_original"]):
                raise ErrorWeb("evidencia", "Un original cambió después de validarse. Revisa y valida de nuevo la captura.")
            objetos = validacion["objetos"]
            lineas = []
            for clase, *coordenadas in sorted(caja_yolo(o, ancho, alto) for o in objetos):
                lineas.append(f"{clase} " + " ".join(f"{v:.10f}" for v in coordenadas) + "\n")
            etiquetas = "".join(lineas)
            if huella in huellas:
                archivo, previas = huellas[huella]
                if etiquetas != previas:
                    raise ErrorWeb("anotacion", "Dos capturas idénticas tienen etiquetas diferentes. Unifica sus anotaciones antes de exportar.")
            else:
                archivo = uid
                huellas[huella] = (archivo, etiquetas)
                zip_file.writestr(f"images/{archivo}.png", imagen, compress_type=ZIP_STORED)
                zip_file.writestr(f"labels/{archivo}.txt", etiquetas)
            escritor.writerow([uid, validacion["id_validacion"], captura["id_dispositivo"], captura["fecha_observacion"] or "",
                               f"images/{archivo}.png", f"labels/{archivo}.txt", huella, validacion["negativa"], len(objetos),
                               json.dumps(sorted({o["clase"] for o in objetos})), json.dumps(referencias, sort_keys=True),
                               json.dumps(objetos, sort_keys=True), "captura_original_anotacion_manual"])
            capturas_vistas.add(uid)
            if buffer.tell() > MAX_BYTES_EXPORTACION:
                raise ErrorWeb("exportacion", "El lote supera 24 MiB. Selecciona menos capturas por descarga.")
        if not huellas:
            raise ErrorWeb("exportacion", "Selecciona al menos una captura apta.")
        clases_yaml = "".join(f"  {indice}: {clase}\n" for indice, clase in enumerate(CLASES))
        zip_file.writestr("dataset.yaml", f"# Conjunto preparado sin división verificada\npath: .\ntrain: null\nval: null\nnames:\n{clases_yaml}")
        zip_file.writestr("manifest.csv", manifiesto.getvalue().encode("utf-8-sig"))
        zip_file.writestr("README.md", """# AnimalSense AI · anotaciones preparadas

Las imágenes PNG son originales. Cada etiqueta usa clase, centro x, centro y,
ancho y alto normalizados al intervalo de 0 a 1. El orden de clases está en
dataset.yaml. Un archivo de etiquetas vacío representa un negativo verificado.

El manifiesto vincula los originales y sus huellas con sus validaciones,
eventos y revisiones vigentes. Las capturas duplicadas exactas pueden apuntar
al mismo par de imagen y etiqueta. Un conflicto de etiquetas bloquea el ZIP.

El esquema de origen carece de un identificador fiable de sesión. train y val
están sin asignar. Antes del entrenamiento, agrupa las imágenes por sesiones
independientes verificadas y asigna grupos completos a cada conjunto. Mantén
imágenes similares en el mismo conjunto y verifica la cobertura de clases.
Este archivo prepara anotaciones. La evaluación y el reentrenamiento están pendientes.

Conserva el archivo en un almacenamiento autorizado para evidencias privadas.
""")
    if buffer.tell() > MAX_BYTES_EXPORTACION:
        raise ErrorWeb("exportacion", "El lote supera 24 MiB. Selecciona menos capturas por descarga.")
    return buffer.getvalue(), len(huellas)
