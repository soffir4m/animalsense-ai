"""Estima apariciones de animales por fuente a partir de detecciones."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from math import hypot, isclose, isfinite
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .config import Configuracion, cargar_configuracion

if TYPE_CHECKING:
    from .detector import DeteccionAnimal, ResultadoDeteccion


Caja = tuple[float, float, float, float]


class EstadoEvento(StrEnum):
    """Estados de una aparición en una fuente."""

    CANDIDATO = "candidato"
    CONFIRMADO = "confirmado"
    AUSENCIA_TEMPORAL = "ausencia_temporal"
    CERRADO = "cerrado"


@dataclass(frozen=True)
class ObservacionAnimal:
    """Predicción original y tiempo del fotograma que la produjo."""

    tiempo_observacion: float
    fecha_observacion: str | None
    deteccion: DeteccionAnimal


@dataclass(frozen=True)
class ResumenClase:
    """Estadísticas acumuladas para una etiqueta predicha."""

    especie: str
    categoria: str
    cantidad: int
    confianza_promedio: float
    confianza_maxima: float


@dataclass(frozen=True)
class EventoAnimal:
    """Instantánea serializable de una aparición estimada."""

    id_evento: str
    id_fuente: str
    especie_predominante: str
    categoria: str
    primera_observacion: float
    ultima_observacion: float
    fecha_primera_observacion: str | None
    fecha_ultima_observacion: str | None
    duracion_observada_segundos: float
    cantidad_observaciones: int
    confianza_promedio: float
    confianza_maxima: float
    estado_revision: str
    estado: EstadoEvento
    confirmado: bool
    clases_observadas: tuple[ResumenClase, ...]
    coincidencia_presencia_humana: bool | None
    observaciones_recientes: tuple[ObservacionAnimal, ...]
    id_captura: str | None = None

    def a_dict(self) -> dict[str, Any]:
        """Devuelve datos que se pueden pasar a json.dumps()."""
        return asdict(self)


@dataclass(frozen=True)
class ActualizacionEventos:
    """Apariciones activas, nuevas confirmaciones y cierres de un fotograma."""

    activos: tuple[EventoAnimal, ...]
    confirmados: tuple[EventoAnimal, ...]
    cerrados: tuple[EventoAnimal, ...]
    presencia_humana_detectada: bool | None


@dataclass
class _EstadisticasClase:
    categoria: str
    cantidad: int = 0
    confianza_total: float = 0.0
    confianza_maxima: float = 0.0
    aceptaciones: int = 0

    def agregar(self, deteccion: DeteccionAnimal) -> None:
        self.cantidad += 1
        self.confianza_total += deteccion.confianza
        self.confianza_maxima = max(self.confianza_maxima, deteccion.confianza)
        self.aceptaciones += deteccion.estado_revision == "aceptacion_automatica"
        if deteccion.categoria == "otra_especie":
            self.categoria = "otra_especie"


@dataclass
class _Aparicion:
    id_fuente: str
    primera: ObservacionAnimal
    ultima: ObservacionAnimal
    recientes: deque[ObservacionAnimal]
    id_evento: str = field(default_factory=lambda: uuid4().hex)
    estado: EstadoEvento = EstadoEvento.CANDIDATO
    confirmado: bool = False
    cantidad: int = 0
    clases: dict[str, _EstadisticasClase] = field(default_factory=dict)
    coincidencia_humana: bool | None = False

    def observar(self, observacion: ObservacionAnimal, presencia: bool | None) -> None:
        self.ultima = observacion
        self.recientes.append(observacion)
        self.cantidad += 1
        deteccion = observacion.deteccion
        estadisticas = self.clases.setdefault(deteccion.especie, _EstadisticasClase(deteccion.categoria))
        estadisticas.agregar(deteccion)
        if presencia is True or (presencia is None and self.coincidencia_humana is False):
            self.coincidencia_humana = presencia

    def instantanea(self) -> EventoAnimal:
        orden = sorted(
            self.clases.items(),
            key=lambda item: (-item[1].cantidad, -item[1].confianza_total, item[0]),
        )
        especie, stats = orden[0]
        resumen = tuple(
            ResumenClase(nombre, clase.categoria, clase.cantidad,
                         clase.confianza_total / clase.cantidad, clase.confianza_maxima)
            for nombre, clase in orden
        )
        aceptacion = (
            self.confirmado
            and stats.categoria == "principal"
            and stats.aceptaciones >= 2
            and 3 * stats.cantidad >= 2 * self.cantidad
        )
        return EventoAnimal(
            id_evento=self.id_evento, id_fuente=self.id_fuente,
            especie_predominante=especie, categoria=stats.categoria,
            primera_observacion=self.primera.tiempo_observacion,
            ultima_observacion=self.ultima.tiempo_observacion,
            fecha_primera_observacion=self.primera.fecha_observacion,
            fecha_ultima_observacion=self.ultima.fecha_observacion,
            duracion_observada_segundos=self.ultima.tiempo_observacion - self.primera.tiempo_observacion,
            cantidad_observaciones=self.cantidad,
            confianza_promedio=stats.confianza_total / stats.cantidad,
            confianza_maxima=stats.confianza_maxima,
            estado_revision="aceptacion_automatica" if aceptacion else "revision_humana",
            estado=self.estado, confirmado=self.confirmado, clases_observadas=resumen,
            coincidencia_presencia_humana=self.coincidencia_humana,
            observaciones_recientes=tuple(self.recientes),
        )


@dataclass
class _Fuente:
    tiempo_anterior: float
    activos: list[_Aparicion] = field(default_factory=list)


def _area(caja: Caja) -> float:
    return (caja[2] - caja[0]) * (caja[3] - caja[1])


def _iou(a: Caja, b: Caja) -> float:
    ancho = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    alto = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    interseccion = ancho * alto
    return interseccion / (_area(a) + _area(b) - interseccion)


def _distancia_relativa(a: Caja, b: Caja) -> float:
    centros = hypot(a[0] + a[2] - b[0] - b[2], a[1] + a[3] - b[1] - b[3]) / 2
    diagonal = min(hypot(a[2] - a[0], a[3] - a[1]), hypot(b[2] - b[0], b[3] - b[1]))
    return centros / diagonal


def _es_persona(deteccion: DeteccionAnimal) -> bool:
    return deteccion.especie == "person" or deteccion.categoria == "presencia_humana"


def _validar_observacion(deteccion: DeteccionAnimal, ancho: int, alto: int) -> None:
    x1, y1, x2, y2 = deteccion.caja_xyxy
    if not (0 <= x1 < x2 <= ancho and 0 <= y1 < y2 <= alto and 0 <= deteccion.confianza <= 1):
        raise ValueError("La detección debe tener una caja dentro del fotograma y confianza entre 0 y 1.")


class GestorEventos:
    """Cuenta apariciones confirmadas y mantiene solo el estado activo por fuente.

    Sin seguimiento temporal devuelve la señal humana, sin generar apariciones.
    Evitar registros repetidos descarta nuevas cajas casi idénticas a otra ya
    usada en el fotograma. Sin animales simultáneos admite una aparición activa
    por fuente, incluida una que todavía esté dentro de la tolerancia de ausencia.
    """

    def __init__(
        self,
        configuracion: Configuracion | None = None,
        *,
        minimo_observaciones: int = 2,
        iou_minimo: float = 0.20,
        distancia_maxima: float = 0.65,
        iou_duplicado: float = 0.90,
        historial_maximo: int = 8,
    ) -> None:
        if type(minimo_observaciones) is not int or minimo_observaciones < 2:
            raise ValueError("minimo_observaciones debe ser un entero de al menos 2.")
        if type(historial_maximo) is not int or historial_maximo < 1:
            raise ValueError("historial_maximo debe ser un entero positivo.")
        if not (0 < iou_minimo <= iou_duplicado <= 1):
            raise ValueError("Los límites IoU deben cumplir 0 < iou_minimo <= iou_duplicado <= 1.")
        if not isfinite(distancia_maxima) or distancia_maxima < 0:
            raise ValueError("distancia_maxima debe ser finita y no negativa.")
        config = configuracion if configuracion is not None else cargar_configuracion(ruta_env=None)
        opciones = config.secciones["eventos"]
        self._seguimiento = opciones["seguimiento_temporal"]
        self._tolerancia = opciones["tolerancia_ausencia_segundos"]
        self._evitar_repetidos = opciones["evitar_registros_repetidos"]
        self._simultaneos = opciones["admitir_animales_simultaneos"]
        self._minimo = minimo_observaciones
        self._iou_minimo = iou_minimo
        self._distancia_maxima = distancia_maxima
        self._iou_duplicado = iou_duplicado
        self._historial_maximo = historial_maximo
        self._fuentes: dict[str, _Fuente] = {}
        self._total_confirmados = 0
        self._cerrado = False

    @property
    def total_confirmados(self) -> int:
        """Conteo acumulado de confirmaciones, incluidas las ya cerradas."""
        return self._total_confirmados

    def actualizar(
        self,
        id_fuente: str,
        resultado: ResultadoDeteccion,
        tiempo_observacion: float,
        *,
        fecha_observacion: datetime | None = None,
    ) -> ActualizacionEventos:
        """Procesa un fotograma; los segundos deben crecer estrictamente por fuente.

        Usa el tiempo del video o segundos de un reloj monotónico en vivo.
        La fecha con zona horaria es opcional y se conserva como metadato.
        """
        if self._cerrado:
            raise RuntimeError("El gestor de eventos ya está cerrado.")
        if not isinstance(id_fuente, str) or not id_fuente.strip():
            raise ValueError("id_fuente debe ser un texto no vacío.")
        if (
            type(tiempo_observacion) not in (int, float)
            or not isfinite(tiempo_observacion)
            or tiempo_observacion < 0
        ):
            raise ValueError("tiempo_observacion debe ser un número finito y no negativo.")
        fuente = self._fuentes.get(id_fuente)
        if fuente is not None and tiempo_observacion <= fuente.tiempo_anterior:
            raise ValueError("tiempo_observacion debe aumentar con cada fotograma de la fuente.")
        fecha = None
        if fecha_observacion is not None:
            if not isinstance(fecha_observacion, datetime) or fecha_observacion.utcoffset() is None:
                raise ValueError("fecha_observacion debe tener información de zona horaria.")
            fecha = fecha_observacion.isoformat()

        señal = getattr(resultado, "presencia_humana_detectada", None)
        presencia = señal if type(señal) is bool else None
        animales = []
        for deteccion in resultado.detecciones:
            if _es_persona(deteccion):
                presencia = True
            elif self._seguimiento and deteccion.categoria in ("principal", "otra_especie"):
                _validar_observacion(deteccion, resultado.ancho, resultado.alto)
                animales.append(deteccion)

        if fuente is None:
            fuente = self._fuentes[id_fuente] = _Fuente(tiempo_observacion)
        fuente.tiempo_anterior = tiempo_observacion
        activos, cerrados = [], []
        # La resta de marcas temporales puede exceder el límite por redondeo.
        # Una tolerancia de cero sigue cerrando ante cualquier avance del reloj.
        margen_numerico = 1e-9 if self._tolerancia > 0 else 0.0
        for aparicion in fuente.activos:
            ausencia = tiempo_observacion - aparicion.ultima.tiempo_observacion
            if ausencia > self._tolerancia and not isclose(
                ausencia, self._tolerancia, rel_tol=0.0, abs_tol=margen_numerico
            ):
                aparicion.estado = EstadoEvento.CERRADO
                cerrados.append(aparicion.instantanea())
            else:
                activos.append(aparicion)
        fuente.activos = activos

        asignaciones = self._asociar(activos, animales)
        confirmados = []
        for indice, aparicion in enumerate(activos):
            if indice not in asignaciones:
                if aparicion.confirmado:
                    aparicion.estado = EstadoEvento.AUSENCIA_TEMPORAL
                continue
            deteccion = animales[asignaciones[indice]]
            aparicion.observar(ObservacionAnimal(tiempo_observacion, fecha, deteccion), presencia)
            if aparicion.cantidad >= self._minimo and not aparicion.confirmado:
                aparicion.confirmado = True
                self._total_confirmados += 1
                aparicion.estado = EstadoEvento.CONFIRMADO
                confirmados.append(aparicion.instantanea())
            elif aparicion.confirmado:
                aparicion.estado = EstadoEvento.CONFIRMADO

        usadas = set(asignaciones.values())
        sin_asignar = sorted(
            (i for i in range(len(animales)) if i not in usadas),
            key=lambda i: (-animales[i].confianza, i),
        )
        for indice in sin_asignar:
            if activos and not self._simultaneos:
                break
            deteccion = animales[indice]
            if self._evitar_repetidos and any(
                _iou(deteccion.caja_xyxy, animales[i].caja_xyxy) >= self._iou_duplicado for i in usadas
            ):
                continue
            observacion = ObservacionAnimal(tiempo_observacion, fecha, deteccion)
            aparicion = _Aparicion(id_fuente, observacion, observacion, deque(maxlen=self._historial_maximo))
            aparicion.observar(observacion, presencia)
            activos.append(aparicion)
            usadas.add(indice)

        return ActualizacionEventos(
            tuple(a.instantanea() for a in activos), tuple(confirmados), tuple(cerrados), presencia
        )

    def _asociar(self, activos: list[_Aparicion], animales: list[DeteccionAnimal]) -> dict[int, int]:
        """Ordena pares compatibles por geometría y reserva cada extremo una vez."""
        pares = []
        for i, aparicion in enumerate(activos):
            anterior = aparicion.ultima.deteccion
            a = anterior.caja_xyxy
            for j, deteccion in enumerate(animales):
                b = deteccion.caja_xyxy
                iou = _iou(a, b)
                distancia = _distancia_relativa(a, b)
                coincide_iou = iou >= self._iou_minimo
                escala_compatible = min(_area(a), _area(b)) >= 0.5 * max(_area(a), _area(b))
                if coincide_iou or (escala_compatible and distancia <= self._distancia_maxima):
                    pares.append((not coincide_iou, -iou, distancia, anterior.especie != deteccion.especie, i, j))
        asignaciones: dict[int, int] = {}
        usadas: set[int] = set()
        for _, _, _, _, i, j in sorted(pares):
            if i not in asignaciones and j not in usadas:
                asignaciones[i] = j
                usadas.add(j)
        return asignaciones

    def cerrar_fuente(self, id_fuente: str) -> tuple[EventoAnimal, ...]:
        """Cierra al terminar o interrumpir la fuente y permite reutilizar su ID."""
        fuente = self._fuentes.pop(id_fuente, None)
        if fuente is None:
            return ()
        for aparicion in fuente.activos:
            aparicion.estado = EstadoEvento.CERRADO
        return tuple(a.instantanea() for a in fuente.activos)

    def cerrar(self) -> tuple[EventoAnimal, ...]:
        """Cierra todas las fuentes y deja de aceptar fotogramas."""
        self._cerrado = True
        return tuple(evento for fuente in tuple(self._fuentes) for evento in self.cerrar_fuente(fuente))
