"""Almacena evidencias locales a partir de resultados ya calculados."""

import json
import logging
from datetime import datetime
from math import ceil, floor
from pathlib import Path
from typing import TypedDict
from uuid import uuid4
from zoneinfo import ZoneInfo

import cv2

from .config import Configuracion, cargar_configuracion
from .detector import DeteccionAnimal, ImagenBGR, ResultadoDeteccion, _validar_imagen, anotar_imagen


_LOGGER = logging.getLogger(__name__)


class ErrorCaptura(RuntimeError):
    """Indica que no se pudo guardar una captura local."""


class MetadatosDeteccion(TypedDict):
    """Predicción y ruta opcional de su recorte."""

    id_clase: int
    especie: str
    confianza: float
    categoria: str
    estado_revision: str
    caja_xyxy: tuple[float, float, float, float]
    id_seguimiento: int | None
    ruta_recorte: str | None


class MetadatosCaptura(TypedDict):
    """Datos serializables de un fotograma y sus evidencias locales."""

    id_captura: str
    fecha_hora: str
    zona_horaria: str
    id_camara: str | None
    id_dispositivo: str | None
    ancho: int
    alto: int
    presencia_humana_detectada: bool | None
    detecciones: list[MetadatosDeteccion]
    rutas: dict[str, str]
    estado_almacenamiento: str
    motivo_bloqueo: str | None


def _metadatos_deteccion(
    deteccion: DeteccionAnimal, ancho: int, alto: int
) -> MetadatosDeteccion:
    if not isinstance(deteccion, DeteccionAnimal):
        raise ValueError("El resultado contiene una detección inválida.")
    if deteccion.categoria not in ("principal", "otra_especie", "presencia_humana"):
        raise ValueError("El resultado contiene una categoría de detección desconocida.")
    try:
        x1, y1, x2, y2 = deteccion.caja_xyxy
        caja_valida = 0 <= x1 < x2 <= ancho and 0 <= y1 < y2 <= alto
        confianza_valida = 0 <= deteccion.confianza <= 1
    except (TypeError, ValueError):
        raise ValueError("La detección tiene una caja o confianza inválida.") from None
    if not caja_valida or not confianza_valida:
        raise ValueError("La caja debe estar dentro del fotograma y la confianza entre 0 y 1.")
    return MetadatosDeteccion(
        id_clase=deteccion.id_clase,
        especie=deteccion.especie,
        confianza=deteccion.confianza,
        categoria=deteccion.categoria,
        estado_revision=deteccion.estado_revision,
        caja_xyxy=(x1, y1, x2, y2),
        id_seguimiento=deteccion.id_seguimiento,
        ruta_recorte=None,
    )


class AlmacenCapturas:
    """Guarda una evidencia por fotograma con las opciones de la configuración."""

    def __init__(self, configuracion: Configuracion | None = None) -> None:
        if configuracion is None:
            configuracion = cargar_configuracion(ruta_env=None)
        opciones = configuracion.secciones["capturas"]
        self._ruta = opciones["ruta_local"]
        self._guardar_original = opciones["guardar_originales"]
        self._guardar_anotada = opciones["guardar_anotadas"]
        self._guardar_recortes = opciones["guardar_recortes"]
        self._zona = ZoneInfo(configuracion.secciones["proyecto"]["zona_horaria"])
        self._camara = configuracion.entorno.get("CAMERA_ID") or None
        self._dispositivo = configuracion.entorno.get("DEVICE_ID") or None

    def guardar(self, imagen: ImagenBGR, resultado: ResultadoDeteccion) -> MetadatosCaptura:
        """Guarda evidencias del mismo fotograma evaluado por el detector.

        El llamador debe mantener juntos el fotograma original y su resultado.
        La coincidencia de dimensiones comprueba la geometría, pero por sí sola
        no permite asociar un resultado con un fotograma concreto.
        """
        _validar_imagen(imagen)
        if not isinstance(resultado, ResultadoDeteccion) or not isinstance(resultado.detecciones, tuple):
            raise ValueError("Se requiere un resultado válido del detector.")
        alto, ancho = imagen.shape[:2]
        if (alto, ancho) != (resultado.alto, resultado.ancho):
            raise ValueError("Las dimensiones del resultado deben coincidir con las del fotograma.")

        detecciones = [_metadatos_deteccion(d, ancho, alto) for d in resultado.detecciones]
        presencia = getattr(resultado, "presencia_humana_detectada", None)
        if any(d["categoria"] == "presencia_humana" or d["especie"] == "person" for d in detecciones):
            presencia = True

        metadatos = MetadatosCaptura(
            id_captura=uuid4().hex,
            fecha_hora=datetime.now(self._zona).isoformat(),
            zona_horaria=self._zona.key,
            id_camara=self._camara,
            id_dispositivo=self._dispositivo,
            ancho=ancho,
            alto=alto,
            presencia_humana_detectada=presencia if type(presencia) is bool else None,
            detecciones=detecciones,
            rutas={},
            estado_almacenamiento="guardada",
            motivo_bloqueo=None,
        )
        if presencia is True:
            metadatos["estado_almacenamiento"] = "omitida_por_presencia_humana"
            metadatos["motivo_bloqueo"] = "Se detectó presencia humana en el fotograma."
        elif presencia is not False:
            metadatos["estado_almacenamiento"] = "omitida_por_privacidad_indeterminada"
            metadatos["motivo_bloqueo"] = "La evaluación de presencia humana es indeterminada."
        elif not any(d["categoria"] in ("principal", "otra_especie") for d in detecciones):
            metadatos["estado_almacenamiento"] = "omitida_sin_animales"
            metadatos["motivo_bloqueo"] = "El fotograma no contiene detecciones animales válidas."
        elif not (self._guardar_original or self._guardar_anotada or self._guardar_recortes):
            metadatos["estado_almacenamiento"] = "almacenamiento_desactivado"
            metadatos["motivo_bloqueo"] = "El guardado de imágenes está desactivado."
        else:
            self._persistir(imagen, resultado, metadatos)
        return metadatos

    def _persistir(
        self, imagen: ImagenBGR, resultado: ResultadoDeteccion, metadatos: MetadatosCaptura
    ) -> None:
        identificador = metadatos["id_captura"]
        carpeta = self._ruta / identificador
        try:
            self._ruta.mkdir(parents=True, exist_ok=True)
            carpeta.mkdir()
        except OSError:
            _LOGGER.error("No se pudo crear la carpeta de captura %s.", identificador)
            raise ErrorCaptura("No se pudo crear una carpeta nueva para la captura.") from None

        escritos: list[Path] = []

        def escribir(nombre: str, contenido: bytes) -> str:
            destino = carpeta / nombre
            with destino.open("xb") as archivo:
                escritos.append(destino)
                archivo.write(contenido)
            return (Path(identificador) / nombre).as_posix()

        def guardar_png(nombre: str, evidencia: ImagenBGR) -> str:
            correcto, datos = cv2.imencode(".png", evidencia)
            if not correcto:
                raise ErrorCaptura("OpenCV no pudo codificar la evidencia.")
            return escribir(nombre, datos.tobytes())

        rutas = metadatos["rutas"]
        try:
            if self._guardar_original:
                rutas["original"] = guardar_png("original.png", imagen)
            if self._guardar_anotada:
                rutas["anotada"] = guardar_png("anotada.png", anotar_imagen(imagen, resultado))
            if self._guardar_recortes:
                for indice, deteccion in enumerate(metadatos["detecciones"], start=1):
                    x1, y1, x2, y2 = deteccion["caja_xyxy"]
                    recorte = imagen[floor(y1):ceil(y2), floor(x1):ceil(x2)]
                    deteccion["ruta_recorte"] = guardar_png(f"recorte_{indice}.png", recorte)
            rutas["metadatos"] = f"{identificador}/metadatos.json"
            contenido = json.dumps(metadatos, ensure_ascii=False, indent=2, allow_nan=False)
            # Publicar el JSON completo al final permite usarlo como marca de captura terminada.
            escribir("metadatos.json.tmp", contenido.encode("utf-8"))
            (carpeta / "metadatos.json.tmp").rename(carpeta / "metadatos.json")
        except (OSError, cv2.error, ErrorCaptura, TypeError, ValueError):
            try:
                for destino in escritos:
                    destino.unlink(missing_ok=True)
                carpeta.rmdir()
            except OSError:
                _LOGGER.warning("No se pudo limpiar por completo la captura %s.", identificador)
            _LOGGER.error("No se pudo guardar la captura %s.", identificador)
            raise ErrorCaptura("No se pudieron guardar las evidencias de la captura.") from None
