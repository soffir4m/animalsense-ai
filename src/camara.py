"""Lectura secuencial de fuentes de video locales y en vivo."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isfinite, nextafter
from threading import Event, Lock
from time import monotonic, sleep

import cv2

from .config import Configuracion, cargar_configuracion
from .detector import ImagenBGR, _validar_imagen


_LOGGER = logging.getLogger(__name__)
_APERTURA_FFMPEG = Lock()
TIEMPO_APERTURA_RTSP_MS = 10000
TIEMPO_LECTURA_RTSP_MS = 5000


class ErrorCamara(RuntimeError):
    """Fallo de apertura o lectura de una fuente de video."""


class LecturaCancelada(ErrorCamara):
    """La fuente recibió una solicitud voluntaria de parada."""


@dataclass(frozen=True)
class Fotograma:
    """Imagen BGR original y marcas temporales para la integración.

    En vivo el tiempo es monotónico y la fecha UTC corresponde a la recepción
    local. En video el tiempo corresponde al archivo y la fecha es desconocida.
    """

    imagen: ImagenBGR = field(repr=False)
    numero: int
    tiempo_observacion: float
    fecha_observacion: datetime | None
    tiempo_estimado: bool = False


@contextmanager
def _opciones_rtsp() -> Iterator[None]:
    """Aplica las opciones del proceso antes de abrir el backend de FFmpeg.

    Los mensajes nativos de compilaciones que ignoren estas opciones pueden
    escapar al control del logging de Python. El bloqueo coordina aperturas de
    este módulo durante la modificación temporal del entorno.
    """
    opciones = {
        "OPENCV_FFMPEG_CAPTURE_OPTIONS": "rtsp_transport;tcp",
        "OPENCV_FFMPEG_DEBUG": "0",
        "OPENCV_FFMPEG_LOGLEVEL": "-8",
    }
    with _APERTURA_FFMPEG:
        anteriores = {nombre: os.environ.get(nombre) for nombre in opciones}
        try:
            os.environ.update(opciones)
            yield
        finally:
            for nombre, valor in anteriores.items():
                if valor is None:
                    os.environ.pop(nombre, None)
                else:
                    os.environ[nombre] = valor


class LectorCamara:
    """Lee RTSP, webcam o un video local para un consumidor secuencial.

    La configuración puede inyectarse desde el cargador central. La instancia
    predeterminada carga el perfil Windows con `.env` deshabilitado. El lector
    conserva la resolución entregada por la fuente. Intenta reducir el búfer
    en vivo, donde el backend lo permite, y no mantiene una cola en Python.
    La señal de cancelación puede activarse desde otro hilo. El callback
    opcional de fases se ejecuta en el hilo propietario de la captura.
    """

    def __init__(
        self,
        configuracion: Configuracion | None = None,
        *,
        tiempo_apertura_ms: int = TIEMPO_APERTURA_RTSP_MS,
        tiempo_lectura_ms: int = TIEMPO_LECTURA_RTSP_MS,
        cancelar: Event | None = None,
        al_cambiar_fase: Callable[[str], None] | None = None,
    ) -> None:
        if type(tiempo_apertura_ms) is not int or tiempo_apertura_ms <= 0:
            raise ValueError("El tiempo de apertura debe ser un entero positivo en milisegundos.")
        if type(tiempo_lectura_ms) is not int or tiempo_lectura_ms <= 0:
            raise ValueError("El tiempo de lectura debe ser un entero positivo en milisegundos.")
        config = configuracion if configuracion is not None else cargar_configuracion(ruta_env=None)
        opciones = config.secciones["camara"]
        self._tipo = opciones["tipo_fuente"]
        self._parametros_rtsp: list[int] = []
        self._origen: str | int
        if self._tipo == "rtsp":
            self._origen = config.entorno.get("CAMERA_RTSP_URL", "")
            if not self._origen:
                raise ValueError("Falta CAMERA_RTSP_URL en la configuración de la cámara.")
            try:
                self._backend_rtsp = cv2.CAP_FFMPEG
                self._parametros_rtsp = [
                    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, tiempo_apertura_ms,
                    cv2.CAP_PROP_READ_TIMEOUT_MSEC, tiempo_lectura_ms,
                ]
            except AttributeError:
                raise ErrorCamara("OpenCV no expone FFmpeg con los tiempos de espera de RTSP.") from None
        elif self._tipo == "webcam":
            self._origen = opciones["indice_webcam"]
        elif self._tipo == "video":
            self._origen = str(opciones["ruta_local"])
        else:
            raise ValueError("LectorCamara admite fuentes rtsp, webcam y video.")
        self._en_vivo = self._tipo != "video"
        self._espera = opciones["espera_reconexion_segundos"]
        self._cancelar = cancelar
        self._al_cambiar_fase = al_cambiar_fase
        self._captura: cv2.VideoCapture | None = None
        self._cerrado = False
        self._fin_video = False
        self._proximo_intento = 0.0
        self._fps_video = 0.0
        self._total_video = 0.0
        self._numero = 0
        self._ultimo_tiempo: float | None = None

    def __enter__(self) -> LectorCamara:
        return self

    def __exit__(self, *_: object) -> None:
        self.cerrar()

    def _programar_reconexion(self) -> None:
        self._proximo_intento = monotonic() + self._espera

    def _fase(self, fase: str) -> None:
        if self._al_cambiar_fase is not None:
            self._al_cambiar_fase(fase)

    def _comprobar_cancelacion(self) -> None:
        if self._cancelar is not None and self._cancelar.is_set():
            raise LecturaCancelada("La lectura de video fue cancelada.")

    def abrir(self) -> None:
        """Realiza un intento de apertura. Los reintentos en vivo respetan la espera."""
        self._comprobar_cancelacion()
        if self._cerrado:
            raise ErrorCamara("El lector está cerrado.")
        if self._captura is not None or self._fin_video:
            return
        espera = self._proximo_intento - monotonic()
        if espera > 0:
            self._fase("espera_reconexion")
            if self._cancelar is None:
                sleep(espera)
            else:
                self._cancelar.wait(espera)
        self._comprobar_cancelacion()
        captura = None
        try:
            self._fase("apertura")
            if self._tipo == "rtsp":
                with _opciones_rtsp():
                    self._comprobar_cancelacion()
                    captura = cv2.VideoCapture(self._origen, self._backend_rtsp, self._parametros_rtsp)
            else:
                captura = cv2.VideoCapture(self._origen)
            self._comprobar_cancelacion()
            if not captura.isOpened():
                raise ErrorCamara("El backend no abrió la fuente.")
            if self._en_vivo:
                self._reducir_buffer(captura)
            else:
                self._fps_video = captura.get(cv2.CAP_PROP_FPS)
                self._total_video = captura.get(cv2.CAP_PROP_FRAME_COUNT)
            self._comprobar_cancelacion()
            self._captura = captura
        except LecturaCancelada:
            raise
        except Exception:
            self._comprobar_cancelacion()
            if self._en_vivo:
                self._programar_reconexion()
            raise ErrorCamara(f"No se pudo abrir la fuente {self._tipo}.") from None
        finally:
            if captura is not None and self._captura is not captura:
                self._liberar(captura)

    @staticmethod
    def _reducir_buffer(captura: cv2.VideoCapture) -> None:
        """Solicita un búfer de un fotograma si el backend admite la propiedad."""
        try:
            captura.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except (AttributeError, cv2.error):
            pass

    def _liberar(self, captura: cv2.VideoCapture) -> None:
        self._fase("liberando")
        try:
            captura.release()
        except Exception:
            self._fase("error_liberacion")
            _LOGGER.warning("No se pudo liberar correctamente la fuente de video.")
        else:
            self._fase("liberada")

    def _desconectar(self) -> None:
        captura, self._captura = self._captura, None
        if captura is not None:
            self._liberar(captura)

    def cerrar(self) -> None:
        """Libera la fuente. Para iniciar otra sesión se crea un lector nuevo."""
        self._cerrado = True
        self._desconectar()

    def _fotograma(self, captura: cv2.VideoCapture, imagen: ImagenBGR) -> Fotograma:
        ultimo = self._ultimo_tiempo
        fecha = None
        estimado = False
        if self._en_vivo:
            tiempo = monotonic()
            if ultimo is not None and tiempo <= ultimo:
                tiempo = nextafter(ultimo, float("inf"))
            fecha = datetime.now(timezone.utc)
        else:
            tiempo = captura.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if not isfinite(tiempo) or tiempo < 0 or (ultimo is not None and tiempo <= ultimo):
                if not isfinite(self._fps_video) or self._fps_video <= 0:
                    raise ErrorCamara("El video no proporciona marcas temporales ni FPS válidos.")
                tiempo = 0.0 if ultimo is None else ultimo + 1 / self._fps_video
                estimado = True
        self._numero += 1
        self._ultimo_tiempo = tiempo
        return Fotograma(imagen, self._numero, tiempo, fecha, estimado)

    def _leer_abierta(self, captura: cv2.VideoCapture) -> Fotograma | None:
        try:
            self._fase("lectura")
            self._comprobar_cancelacion()
            correcto, imagen = captura.read()
            self._comprobar_cancelacion()
            if not correcto:
                if not self._en_vivo and self._numero and not (
                    isfinite(self._total_video) and self._numero < self._total_video
                ):
                    return None
                raise ErrorCamara("Lectura incompleta.")
            _validar_imagen(imagen)
            return self._fotograma(captura, imagen)
        except ErrorCamara:
            raise
        except Exception:
            self._comprobar_cancelacion()
            raise ErrorCamara(f"No se pudo leer un fotograma válido de la fuente {self._tipo}.") from None

    def leer(self) -> Fotograma | None:
        """Devuelve el siguiente fotograma o None al finalizar un video.

        En vivo reintenta tras fallos de apertura o lectura hasta recuperar la
        fuente o interrumpir la operación. Usar con `with` para liberar al salir.
        La señal opcional interrumpe las esperas y lanza LecturaCancelada en
        cuanto devuelve el control una llamada nativa en curso.
        """
        try:
            self._comprobar_cancelacion()
            while not self._fin_video:
                try:
                    self.abrir()
                except LecturaCancelada:
                    raise
                except ErrorCamara:
                    self._comprobar_cancelacion()
                    if not self._en_vivo or self._cerrado:
                        raise
                    _LOGGER.warning("No se pudo abrir la fuente %s. Se reintentará.", self._tipo)
                    continue
                captura = self._captura
                if captura is None:
                    raise ErrorCamara("La fuente de video no está disponible.")
                try:
                    fotograma = self._leer_abierta(captura)
                except LecturaCancelada:
                    raise
                except ErrorCamara:
                    self._comprobar_cancelacion()
                    if not self._en_vivo:
                        raise
                    self._desconectar()
                    self._programar_reconexion()
                    _LOGGER.warning("Se perdió la lectura de la fuente %s. Se reintentará.", self._tipo)
                    continue
                if fotograma is None:
                    self._fin_video = True
                    self._desconectar()
                return fotograma
            return None
        except BaseException:
            self.cerrar()
            raise
