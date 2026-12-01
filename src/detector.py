"""Detección y anotación de animales y personas en fotogramas BGR."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from numpy.typing import NDArray

from .config import RAIZ_PROYECTO, Configuracion, cargar_configuracion


_LOGGER = logging.getLogger(__name__)
# Etiquetas animales de COCO, el conjunto de clases de los pesos preentrenados.
_ANIMALES_COCO = frozenset(
    {"bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe"}
)
ImagenBGR = NDArray[np.uint8]


class ErrorDetector(RuntimeError):
    """Indica un fallo al cargar el modelo o ejecutar la inferencia."""


@dataclass(frozen=True)
class DeteccionAnimal:
    """Predicción con caja (x1, y1, x2, y2) en píxeles de la imagen original."""

    id_clase: int
    especie: str
    confianza: float
    caja_xyxy: tuple[float, float, float, float]
    categoria: Literal["principal", "otra_especie", "presencia_humana"]
    estado_revision: Literal["aceptacion_automatica", "revision_humana"]
    id_seguimiento: int | None = None


@dataclass(frozen=True)
class ResultadoDeteccion:
    """Predicciones retenidas y metadatos compartidos por todo el fotograma.

    La señal humana es True si se detectó una persona y None si la evaluación
    es indeterminada. False indica ausencia de detección humana tras una
    evaluación válida y no garantiza que el fotograma esté libre de personas.
    """

    detecciones: tuple[DeteccionAnimal, ...]
    ancho: int
    alto: int
    tiempo_inferencia_ms: float | None
    presencia_humana_detectada: bool | None = None


def _validar_imagen(imagen: ImagenBGR) -> None:
    if (
        not isinstance(imagen, np.ndarray)
        or imagen.dtype != np.uint8
        or imagen.ndim != 3
        or imagen.shape[2] != 3
        or imagen.size == 0
    ):
        raise ValueError("Se requiere una imagen BGR no vacía de tipo uint8 y tres canales.")


def cargar_imagen(ruta: str | Path) -> ImagenBGR:
    """Lee una imagen BGR. Las rutas relativas parten de la raíz del proyecto."""
    try:
        datos = (RAIZ_PROYECTO / ruta).read_bytes()
        if datos:
            imagen = cv2.imdecode(np.frombuffer(datos, dtype=np.uint8), cv2.IMREAD_COLOR)
            if imagen is not None:
                return imagen
    except (OSError, ValueError, cv2.error):
        pass
    raise ValueError("No se pudo leer el archivo como imagen local.")


class DetectorAnimales:
    """Carga YOLO una vez y reutiliza el modelo entre fotogramas."""

    def __init__(self, configuracion: Configuracion | None = None) -> None:
        if configuracion is None:
            configuracion = cargar_configuracion(ruta_env=None)
        modelo = configuracion.secciones["modelo"]
        especies = configuracion.secciones["especies"]
        self._principales = frozenset(especies["principales"])
        self._registrar_otras = especies["registrar_otras_especies_reconocidas"]
        self._revisar_baja = especies["revisar_baja_confianza"]
        self._minima = modelo["confianza_minima"]
        self._aceptacion = modelo["confianza_aceptacion_automatica"]
        self._detectar_personas = modelo["detectar_personas"]
        self._dispositivo = modelo["dispositivo"]
        self._tamano = modelo["tamano_inferencia"]

        try:
            from ultralytics import YOLO

            self._modelo = YOLO(str(modelo["ruta_pesos"]), task="detect")
        except Exception as error:
            _LOGGER.error("Falló la carga del modelo YOLO (%s).", type(error).__name__)
            raise ErrorDetector("No se pudo cargar YOLO. Revisa Ultralytics y los pesos.") from None
        _LOGGER.info("Modelo YOLO cargado.")

    def detectar_archivo(self, ruta: str | Path) -> ResultadoDeteccion:
        """Aplica el detector a un archivo de imagen local."""
        return self.detectar(cargar_imagen(ruta))

    def detectar(self, imagen: ImagenBGR) -> ResultadoDeteccion:
        """Detecta animales y presencia humana sin modificar el fotograma BGR."""
        _validar_imagen(imagen)
        alto, ancho = imagen.shape[:2]
        try:
            (resultado,) = self._modelo.predict(
                source=imagen,
                conf=self._minima,
                imgsz=self._tamano,
                device=self._dispositivo,
                verbose=False,
                save=False,
            )
            cajas = getattr(resultado, "boxes", None)
            if cajas is not None:
                cajas = cajas.cpu()
        except Exception as error:
            _LOGGER.error("Falló la inferencia de YOLO (%s).", type(error).__name__)
            raise ErrorDetector("No se pudo ejecutar YOLO sobre el fotograma.") from None

        detecciones = []
        presencia_humana_detectada: bool | None = False
        nombres = getattr(resultado, "names", None)
        # Los nombres de clase compartidos por los backends deben incluir person
        # para interpretar la falta de detecciones humanas.
        evaluacion_completa = (
            cajas is not None and isinstance(nombres, Mapping) and "person" in nombres.values()
        )
        if cajas is not None:
            for caja in cajas:
                try:
                    clase = caja.cls.item()
                    id_clase = int(clase)
                    especie = nombres[id_clase]
                    confianza = float(caja.conf.item())
                    if (
                        id_clase < 0 or id_clase != clase
                        or not isinstance(especie, str) or not especie.strip()
                    ):
                        raise ValueError("Clase inválida.")
                    if not 0 <= confianza <= 1:
                        raise ValueError("Confianza inválida.")
                except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
                    evaluacion_completa = False
                    continue
                if especie == "person" and confianza >= self._minima:
                    presencia_humana_detectada = True
                try:
                    x1, y1, x2, y2 = caja.xyxy[0].tolist()
                    if not (0 <= x1 < x2 <= ancho and 0 <= y1 < y2 <= alto):
                        raise ValueError("Coordenadas inválidas.")
                except (AttributeError, IndexError, TypeError, ValueError, OverflowError):
                    evaluacion_completa = False
                    continue
                if confianza < self._minima:
                    continue
                if especie == "person":
                    if not self._detectar_personas:
                        continue
                    categoria = "presencia_humana"
                elif especie in _ANIMALES_COCO:
                    categoria = "principal" if especie in self._principales else "otra_especie"
                else:
                    continue
                baja_confianza = confianza < self._aceptacion
                if baja_confianza and not self._revisar_baja:
                    continue
                if categoria == "otra_especie" and not self._registrar_otras:
                    continue
                try:
                    seguimiento = caja.id
                    id_seguimiento = int(seguimiento.item()) if seguimiento is not None else None
                except (AttributeError, IndexError, TypeError, ValueError, OverflowError):
                    evaluacion_completa = False
                    continue
                detecciones.append(
                    DeteccionAnimal(
                        id_clase=id_clase,
                        especie=especie,
                        confianza=confianza,
                        caja_xyxy=(x1, y1, x2, y2),
                        categoria=categoria,
                        estado_revision=(
                            "revision_humana" if baja_confianza or categoria == "otra_especie"
                            else "aceptacion_automatica"
                        ),
                        id_seguimiento=id_seguimiento,
                    )
                )
        tiempos = getattr(resultado, "speed", None)
        tiempo = tiempos.get("inference") if isinstance(tiempos, Mapping) else None
        if not presencia_humana_detectada and not evaluacion_completa:
            presencia_humana_detectada = None
        return ResultadoDeteccion(
            tuple(detecciones), ancho, alto, tiempo,
            presencia_humana_detectada=presencia_humana_detectada,
        )


def anotar_imagen(imagen: ImagenBGR, resultado: ResultadoDeteccion) -> ImagenBGR:
    """Dibuja las cajas y etiquetas sobre una copia del fotograma original."""
    _validar_imagen(imagen)
    if imagen.shape[:2] != (resultado.alto, resultado.ancho):
        raise ValueError("Las dimensiones de la imagen no coinciden con las de la detección.")
    anotada = imagen.copy()
    for deteccion in resultado.detecciones:
        x1, y1, x2, y2 = (round(coordenada) for coordenada in deteccion.caja_xyxy)
        color = (0, 180, 0) if deteccion.estado_revision == "aceptacion_automatica" else (0, 180, 255)
        etiqueta = f"{deteccion.especie} {deteccion.confianza:.1%}"
        cv2.rectangle(anotada, (x1, y1), (x2, y2), color, 2)
        posicion = (x1, max(14, y1 - 6))
        cv2.putText(anotada, etiqueta, posicion, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3)
        cv2.putText(anotada, etiqueta, posicion, cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1)
    return anotada
