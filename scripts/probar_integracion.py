"""Mide recepción e inferencia sin ventana, con eventos y capturas opcionales."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from threading import Condition, Event, Thread
from time import perf_counter
from typing import Any

from scripts.probar_camara import _configurar, _duracion_positiva, _tipo_solicitado
from scripts.probar_eventos import _exportar_json, _guardar_si_corresponde
from src.camara import TIEMPO_APERTURA_RTSP_MS, ErrorCamara, Fotograma, LectorCamara, LecturaCancelada
from src.capturas import AlmacenCapturas, ErrorCaptura, MetadatosCaptura
from src.config import Configuracion, ErrorConfiguracion
from src.detector import DetectorAnimales, ErrorDetector, ResultadoDeteccion
from src.eventos import ActualizacionEventos, EventoAnimal, GestorEventos


_PREFIJO = "METRICAS_INTEGRACION "
_INTERVALO_INFORME = 0.2
# La cancelación deja retornar como máximo una operación nativa ya iniciada.
# La apertura RTSP tiene el mayor límite. Se reservan 2 s para liberar y publicar.
_GRACIA_CIERRE = TIEMPO_APERTURA_RTSP_MS / 1000 + 2.0
_ESPERA_RECOLECCION = 1.0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"), metavar="YAML",
                        help="Perfil YAML (por defecto: %(default)s).")
    fuentes = parser.add_mutually_exclusive_group()
    fuentes.add_argument("--rtsp", action="store_true", help="Usa CAMERA_RTSP_URL del entorno del proceso.")
    fuentes.add_argument("--webcam", type=int, metavar="INDICE", help="Selecciona la webcam por índice.")
    fuentes.add_argument("--video", type=Path, metavar="ARCHIVO", help="Reproduce un video local según sus tiempos.")
    parser.add_argument("--duracion", type=_duracion_positiva, default=30.0, metavar="SEGUNDOS",
                        help="Plazo de la prueba, incluida la inicialización (por defecto: %(default)s s).")
    parser.add_argument("--max-fotogramas", type=int, metavar="N", help="Limita los intentos de inferencia.")
    parser.add_argument("--eventos", action="store_true", help="Registra apariciones de animales.")
    parser.add_argument("--guardar-capturas", action="store_true",
                        help="Guarda evidencias locales cuando la privacidad lo permite (requiere --eventos).")
    parser.add_argument("--salida-json", type=Path, metavar="ARCHIVO", help="Escribe el informe en un JSON nuevo.")
    return parser


@dataclass
class _Tiempos:
    cantidad: int = 0
    suma: float = 0.0
    maxima: float | None = None

    def registrar(self, milisegundos: float) -> None:
        self.cantidad += 1
        self.suma += milisegundos
        self.maxima = milisegundos if self.maxima is None else max(self.maxima, milisegundos)

    def resumir(self) -> dict[str, float | None]:
        return {
            "promedio_ms": self.suma / self.cantidad if self.cantidad else None,
            "maximo_ms": self.maxima,
        }


@dataclass(frozen=True)
class _Inferencia:
    fotograma: Fotograma
    inicio: float
    tramo: int


@dataclass(frozen=True)
class _CambioTramo:
    numero: int


class _EventosIntegrados:
    """Estado de eventos y capturas manejado solo por el consumidor de inferencias."""

    def __init__(self, config: Configuracion, id_fuente: str, guardar_capturas: bool) -> None:
        self.gestor = GestorEventos(config)
        self.almacen = AlmacenCapturas(config) if guardar_capturas else None
        self.id_fuente = id_fuente
        self.tramo = 1
        self.registros: dict[str, dict[str, Any]] = {}
        self.referencias: dict[str, str] = {}
        self.bloqueos: dict[str, dict[str, Any]] = {}
        self.capturas: list[dict[str, Any]] = []
        self.especies: Counter[str] = Counter()
        self.revisiones: Counter[str] = Counter()
        self.cierres: Counter[str] = Counter()
        self.maximo_simultaneos = 0
        self.intentos_captura = 0
        self.bloqueos_privacidad = 0
        self.otras_omisiones = 0
        self.errores_escritura = 0
        self.tiempos_escritura = _Tiempos()

    def _cerrar(self, eventos: tuple[EventoAnimal, ...], motivo: str) -> None:
        for evento in eventos:
            if evento.confirmado:
                datos = evento.a_dict()
                datos.update(
                    tramo=self.tramo, motivo_cierre=motivo,
                    id_captura=self.referencias.pop(evento.id_evento, None),
                    ultimo_bloqueo_captura=self.bloqueos.pop(evento.id_evento, None),
                )
                self.registros[evento.id_evento] = datos
                self.especies[evento.especie_predominante] += 1
                self.revisiones[evento.estado_revision] += 1
                self.cierres[motivo] += 1

    def cambiar_tramo(self, nuevo: int) -> None:
        if self.tramo != nuevo:
            self._cerrar(self.gestor.cerrar_fuente(self.id_fuente), "desconexion")
            self.tramo = nuevo

    def observar(self, fotograma: Fotograma, resultado: ResultadoDeteccion) -> ActualizacionEventos:
        cambio = self.gestor.actualizar(
            self.id_fuente, resultado, fotograma.tiempo_observacion,
            fecha_observacion=fotograma.fecha_observacion,
        )
        self._cerrar(cambio.cerrados, "tolerancia_ausencia")
        observados = sum(
            e.confirmado and e.ultima_observacion == fotograma.tiempo_observacion for e in cambio.activos
        )
        self.maximo_simultaneos = max(self.maximo_simultaneos, observados)
        return cambio

    def guardar(self, fotograma: Fotograma, resultado: ResultadoDeteccion, cambio: ActualizacionEventos) -> None:
        if self.almacen is None:
            return
        nuevas: dict[str, MetadatosCaptura] = {}
        omisiones: dict[str, dict[str, Any]] = {}
        inicio = perf_counter()
        try:
            por_privacidad = _guardar_si_corresponde(
                self.almacen, fotograma.imagen, resultado, cambio, fotograma.tiempo_observacion,
                self.referencias, nuevas, omisiones,
            )
        except ErrorCaptura:
            # Solo el almacén puede lanzar este error, después de identificar eventos elegibles.
            self.intentos_captura += 1
            self.errores_escritura += 1
            self.tiempos_escritura.registrar((perf_counter() - inicio) * 1000)
            return
        if not (nuevas or omisiones):
            return
        self.intentos_captura += 1
        origen = {
            "numero_fotograma": fotograma.numero,
            "tramo": self.tramo,
            "tiempo_observacion": fotograma.tiempo_observacion,
            "fecha_observacion": fotograma.fecha_observacion.isoformat() if fotograma.fecha_observacion else None,
        }
        if nuevas:
            self.tiempos_escritura.registrar((perf_counter() - inicio) * 1000)
            for captura in nuevas.values():
                self.capturas.append({
                    **origen, "id_captura": captura["id_captura"], "fecha_guardado": captura["fecha_hora"],
                    "rutas": captura["rutas"],
                    "rutas_recortes": [d["ruta_recorte"] for d in captura["detecciones"] if d["ruta_recorte"]],
                })
        else:
            self.bloqueos_privacidad += por_privacidad
            self.otras_omisiones += not por_privacidad
            self.bloqueos.update((identificador, {**origen, **omision}) for identificador, omision in omisiones.items())

    def finalizar(self, motivo: str) -> dict[str, Any]:
        self._cerrar(self.gestor.cerrar(), motivo)
        return {"cerrados": list(self.registros.values()), "capturas": self.capturas}

    def resumen(self) -> dict[str, Any]:
        return {
            "id_fuente": self.id_fuente, "tramo": self.tramo,
            "confirmados": self.gestor.total_confirmados,
            "cerrados": len(self.registros),
            "confirmados_sin_cierre_registrado": self.gestor.total_confirmados - len(self.registros),
            "cerrados_por_especie": dict(self.especies), "motivos_cierre": dict(self.cierres),
            "aceptacion_automatica": self.revisiones["aceptacion_automatica"],
            "revision_humana": self.revisiones["revision_humana"],
            "maximo_confirmados_observados_simultaneamente": self.maximo_simultaneos,
            "capturas": {
                "intentos": self.intentos_captura, "guardadas": len(self.capturas),
                "bloqueos_privacidad": self.bloqueos_privacidad, "otras_omisiones": self.otras_omisiones,
                "errores_escritura": self.errores_escritura,
                "tiempo_escritura": {**self.tiempos_escritura.resumir(), "total_ms": self.tiempos_escritura.suma},
            },
        }


@dataclass
class _Sesion:
    """Estado compartido. La condición protege la ranura y los contadores."""

    tipo_fuente: str | None
    eventos_habilitados: bool = False
    capturas_habilitadas: bool = False
    tramo: int = 1
    resumen_eventos: dict[str, Any] | None = None
    condicion: Condition = field(default_factory=Condition)
    cancelar: Event = field(default_factory=Event)
    pendiente: tuple[Fotograma, float] | None = None
    ultimo_numero: int = 0
    fin_video: bool = False
    estado: str = "en_curso"
    error: str | None = None
    modelo: str | None = None
    fps_objetivo: float | None = None
    inicializacion_modelo_s: float | None = None
    inicio_operacion: float | None = None
    fase_receptor: str = "sin_iniciar"
    fase_al_confirmar_parada: str | None = None
    acuse_parada_en: float | None = None
    inicio_liberacion_en: float | None = None
    fin_liberacion_en: float | None = None
    liberacion_exitosa: bool | None = None
    fin_receptor_en: float | None = None
    recibidos: int = 0
    reemplazados: int = 0
    descartados_desconexion: int = 0
    intentos: int = 0
    exitosas: int = 0
    fallidas: int = 0
    fallos_apertura: int = 0
    fallos_lectura: int = 0
    reconexiones: int = 0
    recuperacion_pendiente: bool = False
    inferencia: _Tiempos = field(default_factory=_Tiempos)
    primera_inferencia_ms: float | None = None
    inferencias_posteriores: _Tiempos = field(default_factory=_Tiempos)
    espera_local: _Tiempos = field(default_factory=_Tiempos)
    clases: Counter[str] = field(default_factory=Counter)
    categorias: Counter[str] = field(default_factory=Counter)
    suma_confianza: dict[str, float] = field(default_factory=dict)
    presencia: Counter[bool | None] = field(default_factory=Counter)
    al_perder_lectura: Callable[[], None] | None = field(default=None, repr=False)

    def detener(self, estado: str, error: str | None = None) -> None:
        with self.condicion:
            if self.estado == "en_curso":
                self.estado, self.error = estado, error
                self.acuse_parada_en = perf_counter()
                self.fase_al_confirmar_parada = self.fase_receptor
                self.cancelar.set()
            self.condicion.notify_all()

    def registrar_fase(self, fase: str) -> None:
        with self.condicion:
            self.fase_receptor = fase
            if fase == "liberando":
                self.inicio_liberacion_en = perf_counter()
                self.fin_liberacion_en = None
                self.liberacion_exitosa = None
            elif fase in ("liberada", "error_liberacion"):
                self.fin_liberacion_en = perf_counter()
                self.liberacion_exitosa = fase == "liberada"
            elif fase == "terminado":
                self.fin_receptor_en = perf_counter()

    def publicar(self, fotograma: Fotograma, recibido: float) -> bool:
        with self.condicion:
            if self.estado != "en_curso":
                return False
            if fotograma.numero <= self.ultimo_numero:
                self.detener("error", "El lector entregó un número de fotograma repetido o fuera de orden.")
                return False
            self.ultimo_numero = fotograma.numero
            self.recibidos += 1
            self.reemplazados += self.pendiente is not None
            self.pendiente = fotograma, recibido
            if self.recuperacion_pendiente:
                self.reconexiones += 1
                self.recuperacion_pendiente = False
            self.condicion.notify_all()
            return True

    def tomar(self, siguiente: float, tramo_actual: int | None = None) -> _Inferencia | _CambioTramo | None:
        """Retira la ranura cuando corresponde iniciar otro intento."""
        with self.condicion:
            while self.estado == "en_curso":
                if tramo_actual is not None and tramo_actual != self.tramo:
                    return _CambioTramo(self.tramo)
                if self.pendiente is None:
                    if self.fin_video:
                        self.detener("fin_video")
                        break
                    self.condicion.wait()
                    continue
                inicio = perf_counter()
                if inicio < siguiente:
                    self.condicion.wait(siguiente - inicio)
                    continue
                fotograma, recibido = self.pendiente
                self.pendiente = None
                self.intentos += 1
                self.espera_local.registrar((inicio - recibido) * 1000)
                return _Inferencia(fotograma, inicio, self.tramo)
            return None

    def registrar_resultado(self, resultado: ResultadoDeteccion, inicio: float) -> None:
        with self.condicion:
            self.exitosas += 1
            duracion = (perf_counter() - inicio) * 1000
            self.inferencia.registrar(duracion)
            if self.intentos == 1:
                self.primera_inferencia_ms = duracion
            else:
                self.inferencias_posteriores.registrar(duracion)
            for deteccion in resultado.detecciones:
                self.clases[deteccion.especie] += 1
                self.categorias[deteccion.categoria] += 1
                especie = deteccion.especie
                self.suma_confianza[especie] = self.suma_confianza.get(especie, 0.0) + deteccion.confianza
            self.presencia[resultado.presencia_humana_detectada] += 1

    def informe(self, *, final: bool, registros: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.condicion:
            en_curso = self.intentos - self.exitosas - self.fallidas
            pendiente = int(self.pendiente is not None)
            segundos = perf_counter() - self.inicio_operacion if self.inicio_operacion is not None else None
            informe = {
                "tipo_fuente": self.tipo_fuente,
                "estado": self.estado,
                "error": self.error,
                "final": final,
                "modelo": self.modelo,
                "fps_objetivo": self.fps_objetivo,
                "inicializacion_modelo_s": self.inicializacion_modelo_s,
                "duracion_operacion_s": segundos,
                "recepcion": {
                    "fotogramas_recibidos": self.recibidos,
                    "descartados_por_reemplazo": self.reemplazados,
                    "descartados_por_desconexion": self.descartados_desconexion,
                    "pendientes": pendiente,
                    "fps": self.recibidos / segundos if segundos else None,
                },
                "inferencia": {
                    "intentos": self.intentos, "exitosas": self.exitosas, "fallidas": self.fallidas,
                    "en_curso": en_curso, "fps": self.exitosas / segundos if segundos else None,
                    "tiempo": self.inferencia.resumir(), "espera_local": self.espera_local.resumir(),
                    "primera_ms": self.primera_inferencia_ms,
                    "posteriores_promedio_ms": self.inferencias_posteriores.resumir()["promedio_ms"],
                },
                "totales_conciliados": (
                    self.recibidos == self.reemplazados + self.descartados_desconexion + self.intentos + pendiente
                ),
                "detecciones": {
                    "por_clase": dict(self.clases), "por_categoria": dict(self.categorias),
                    "confianza_promedio_por_clase": {
                        etiqueta: self.suma_confianza[etiqueta] / cantidad
                        for etiqueta, cantidad in self.clases.items()
                    },
                    "fotogramas_presencia_humana": {
                        "detectada": self.presencia[True], "no_detectada": self.presencia[False],
                        "indeterminada": self.presencia[None],
                    },
                },
                "conectividad": {
                    "fallos_apertura_observados": self.fallos_apertura,
                    "fallos_lectura_observados": self.fallos_lectura,
                    "reconexiones_observadas": self.reconexiones,
                },
                "cierre": {
                    "acuse_parada_en": self.acuse_parada_en,
                    "fase_al_confirmar_parada": self.fase_al_confirmar_parada,
                    "fase_receptor": self.fase_receptor,
                    "inicio_liberacion_en": self.inicio_liberacion_en,
                    "fin_liberacion_en": self.fin_liberacion_en,
                    "liberacion_exitosa": self.liberacion_exitosa,
                    "fin_receptor_en": self.fin_receptor_en,
                },
            }
            if self.eventos_habilitados:
                informe["eventos"] = {
                    "habilitados": True, "capturas_habilitadas": self.capturas_habilitadas,
                    "resumen": self.resumen_eventos, "registros": registros,
                }
            return informe


class _AvisosLectura(logging.Handler):
    """Traduce los avisos observables del lector a contadores y descarta su ranura."""

    def __init__(self, sesion: _Sesion) -> None:
        super().__init__(logging.WARNING)
        self.sesion = sesion

    def emit(self, record: logging.LogRecord) -> None:
        sesion = self.sesion
        with sesion.condicion:
            if record.msg == "No se pudo abrir la fuente %s. Se reintentará.":
                sesion.fallos_apertura += 1
            elif record.msg == "Se perdió la lectura de la fuente %s. Se reintentará.":
                sesion.fallos_lectura += 1
                sesion.recuperacion_pendiente = True
                sesion.descartados_desconexion += sesion.pendiente is not None
                sesion.pendiente = None
                sesion.tramo += 1
                if sesion.al_perder_lectura is not None:
                    sesion.al_perder_lectura()
                sesion.condicion.notify_all()


def _recibir(config: Configuracion, sesion: _Sesion) -> None:
    """Posee el lector desde la apertura hasta la liberación."""
    logger = logging.getLogger("src.camara")
    avisos = _AvisosLectura(sesion)
    logger.addHandler(avisos)
    logger.propagate = False
    origen_video: tuple[float, float] | None = None
    lectura = False
    try:
        with LectorCamara(config, cancelar=sesion.cancelar, al_cambiar_fase=sesion.registrar_fase) as lector:
            try:
                lector.abrir()
            except LecturaCancelada:
                raise
            except ErrorCamara:
                with sesion.condicion:
                    sesion.fallos_apertura += 1
                if sesion.tipo_fuente == "video":
                    raise
            lectura = True
            while True:
                with sesion.condicion:
                    if sesion.estado != "en_curso":
                        return
                fotograma = lector.leer()
                recibido = perf_counter()
                if fotograma is None:
                    with sesion.condicion:
                        sesion.fin_video = True
                        sesion.condicion.notify_all()
                    return
                if sesion.tipo_fuente == "video":
                    if origen_video is None:
                        origen_video = perf_counter(), fotograma.tiempo_observacion
                    reloj, primer_tiempo = origen_video
                    espera = reloj + (fotograma.tiempo_observacion - primer_tiempo) - perf_counter()
                    with sesion.condicion:
                        if espera > 0 and sesion.condicion.wait_for(lambda: sesion.estado != "en_curso", espera):
                            return
                    recibido = perf_counter()
                if not sesion.publicar(fotograma, recibido):
                    return
    except LecturaCancelada:
        pass
    except KeyboardInterrupt:
        sesion.detener("interrumpida")
    except Exception:
        if lectura:
            with sesion.condicion:
                sesion.fallos_lectura += 1
        sesion.detener("error", "Falló la lectura de video." if lectura else "Falló la apertura de video.")
    finally:
        logger.removeHandler(avisos)
        sesion.registrar_fase("terminado")


def _publicar(sesion: _Sesion, *, final: bool = False, registros: dict[str, Any] | None = None) -> None:
    informe = sesion.informe(final=final, registros=registros)
    print(_PREFIJO + json.dumps(informe, ensure_ascii=True, allow_nan=False), flush=True)


def _ejecutar_hijo() -> None:
    """Ejecuta recepción e inferencia dentro del mismo proceso."""
    args = _parser().parse_args()
    sesion = _Sesion(_tipo_solicitado(args), args.eventos, args.guardar_capturas)
    terminar_reportes = Event()

    def vigilar_salida() -> None:
        try:
            os.read(sys.stdin.fileno(), 1)
        except OSError:
            pass
        sesion.detener("detenida")

    def reportar() -> None:
        while not terminar_reportes.wait(_INTERVALO_INFORME):
            _publicar(sesion)

    Thread(target=vigilar_salida, daemon=True).start()
    reportero = Thread(target=reportar, daemon=True)
    reportero.start()
    receptor: Thread | None = None
    eventos: _EventosIntegrados | None = None
    registros: dict[str, Any] | None = None
    try:
        config = _configurar(args)
        tipo_fuente = config.secciones["camara"]["tipo_fuente"]
        with sesion.condicion:
            sesion.tipo_fuente = tipo_fuente
            sesion.modelo = config.secciones["modelo"]["ruta_pesos"].name
            sesion.fps_objetivo = config.secciones["camara"]["fps_procesamiento"]
        if args.eventos:
            # Cada ejecución usa una sola fuente lógica. Nunca se usa la URL como identificador.
            eventos = _EventosIntegrados(config, tipo_fuente, args.guardar_capturas)
            with sesion.condicion:
                sesion.resumen_eventos = eventos.resumen()
        intervalo = 1 / sesion.fps_objetivo
        inicio = perf_counter()
        detector = DetectorAnimales(config)
        with sesion.condicion:
            sesion.inicializacion_modelo_s = perf_counter() - inicio
            if sesion.estado != "en_curso":
                return
            sesion.inicio_operacion = perf_counter()
            sesion.fase_receptor = "iniciando"
        receptor = Thread(target=_recibir, args=(config, sesion))
        receptor.start()
        siguiente = 0.0
        while (seleccion := sesion.tomar(siguiente, eventos.tramo if eventos is not None else None)) is not None:
            if isinstance(seleccion, _CambioTramo):
                assert eventos is not None
                eventos.cambiar_tramo(seleccion.numero)
                with sesion.condicion:
                    sesion.resumen_eventos = eventos.resumen()
                continue
            fotograma, inicio = seleccion.fotograma, seleccion.inicio
            siguiente = inicio + intervalo
            try:
                resultado = detector.detectar(fotograma.imagen)
            except Exception:
                with sesion.condicion:
                    sesion.fallidas += 1
                    if sesion.intentos == 1:
                        sesion.primera_inferencia_ms = (perf_counter() - inicio) * 1000
                sesion.detener("error", "Falló una inferencia. Revisa el modelo y el perfil seleccionados.")
                break
            sesion.registrar_resultado(resultado, inicio)
            if eventos is not None:
                eventos.cambiar_tramo(seleccion.tramo)
                cambio = eventos.observar(fotograma, resultado)
                with sesion.condicion:
                    sesion.resumen_eventos = eventos.resumen()
                if args.guardar_capturas:
                    eventos.guardar(fotograma, resultado, cambio)
                    with sesion.condicion:
                        sesion.resumen_eventos = eventos.resumen()
            if sesion.intentos == args.max_fotogramas:
                sesion.detener("limite_fotogramas")
    except ErrorConfiguracion as error:
        sesion.detener("error", str(error))
    except ErrorDetector:
        sesion.detener("error", "No se pudo inicializar el detector con el modelo seleccionado.")
    except KeyboardInterrupt:
        sesion.detener("interrumpida")
    except Exception:
        sesion.detener("error", "La prueba de integración falló.")
    finally:
        if receptor is not None:
            receptor.join(timeout=_GRACIA_CIERRE)
        # El último aviso de desconexión puede llegar mientras el lector se libera.
        # Si sigue bloqueado, solo se conservan las instantáneas ya publicadas.
        if eventos is not None and (receptor is None or not receptor.is_alive()):
            try:
                with sesion.condicion:
                    tramo, motivo = sesion.tramo, sesion.estado
                eventos.cambiar_tramo(tramo)
                registros = eventos.finalizar(motivo)
                with sesion.condicion:
                    sesion.resumen_eventos = eventos.resumen()
            except Exception:
                registros = None
                with sesion.condicion:
                    sesion.error = sesion.error or "No se pudieron finalizar los eventos."
        terminar_reportes.set()
        reportero.join(timeout=_ESPERA_RECOLECCION)
        if not reportero.is_alive():
            final = receptor is None or not receptor.is_alive()
            _publicar(sesion, final=final, registros=registros if final else None)


def _supervisar(args: argparse.Namespace, argumentos: list[str]) -> dict[str, Any]:
    """Conserva el último informe y para el trabajo aunque la lectura siga bloqueada."""
    inicio = perf_counter()
    informe = _Sesion(_tipo_solicitado(args), args.eventos, args.guardar_capturas).informe(final=False)
    mediciones_recibidas = False
    estado_parada = None
    fuerza_solicitada = None
    informe_final_en: float | None = None
    mensajes: Queue[tuple[dict[str, Any], float] | None] = Queue()
    comando = [
        sys.executable, "-B", "-c", "from scripts.probar_integracion import _ejecutar_hijo; _ejecutar_hijo()",
        *argumentos,
    ]
    proceso = subprocess.Popen(
        comando, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert proceso.stdout is not None and proceso.stdin is not None
    salida = proceso.stdout
    campos = frozenset(informe)

    def recibir() -> None:
        try:
            for linea in salida:
                if linea.startswith(_PREFIJO):
                    try:
                        mensaje = json.loads(linea[len(_PREFIJO):])
                    except ValueError:
                        continue
                    if isinstance(mensaje, dict) and mensaje.keys() == campos:
                        mensajes.put((mensaje, perf_counter()))
        finally:
            mensajes.put(None)

    def registrar(mensaje: tuple[dict[str, Any], float]) -> None:
        nonlocal informe, mediciones_recibidas, informe_final_en
        datos, recibido_en = mensaje
        if informe_final_en is None:
            informe = datos
            mediciones_recibidas = True
            if datos["final"] is True:
                informe_final_en = recibido_en

    receptor = Thread(target=recibir, daemon=True)
    receptor.start()
    try:
        while informe["estado"] == "en_curso":
            restante = args.duracion - (perf_counter() - inicio)
            if restante <= 0:
                estado_parada = "limite_duracion"
                break
            try:
                mensaje = mensajes.get(timeout=min(restante, _INTERVALO_INFORME))
            except Empty:
                continue
            if mensaje is None:
                break
            registrar(mensaje)
    except KeyboardInterrupt:
        estado_parada = "interrumpida"
    finally:
        solicitud_en = perf_counter()
        fase_solicitud = informe["cierre"]["fase_receptor"] if mediciones_recibidas else None
        try:
            proceso.stdin.close()
            proceso.wait(timeout=max(0, _GRACIA_CIERRE - (perf_counter() - solicitud_en)))
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            if proceso.poll() is None:
                fuerza_solicitada = "interrupcion_durante_cierre" if isinstance(error, KeyboardInterrupt) else "plazo_agotado"
                proceso.kill()
                try:
                    proceso.wait(timeout=_ESPERA_RECOLECCION)
                except (subprocess.TimeoutExpired, KeyboardInterrupt):
                    pass
        salida_observada_en = perf_counter() if proceso.poll() is not None else None
        receptor.join(timeout=_ESPERA_RECOLECCION)
        if not receptor.is_alive():
            salida.close()
        while not mensajes.empty():
            mensaje = mensajes.get_nowait()
            if mensaje is not None:
                registrar(mensaje)

    informe.pop("final")
    estado_trabajador = informe["estado"] if mediciones_recibidas else None
    motivo_solicitud = estado_parada or (estado_trabajador if estado_trabajador != "en_curso" else None)
    if estado_parada is not None:
        informe["estado"] = estado_parada
    elif informe["estado"] == "en_curso" or (
        fuerza_solicitada is None and proceso.returncode not in (0, None)
    ):
        informe.update(estado="error", error=informe["error"] or "El proceso de integración terminó inesperadamente.")
    cierre = informe["cierre"]
    fase = cierre["fase_receptor"]
    motivo_forzado = fuerza_solicitada
    if fuerza_solicitada == "plazo_agotado":
        if informe_final_en is not None:
            motivo_forzado = "proceso_activo_tras_informe_final"
        elif informe["inferencia"]["en_curso"]:
            motivo_forzado = "inferencia_en_curso"
        elif fase in ("apertura", "lectura", "liberando", "espera_reconexion"):
            motivo_forzado = f"receptor_en_{fase}"
        elif cierre["acuse_parada_en"] is None:
            motivo_forzado = "sin_acuse_de_parada"
        else:
            motivo_forzado = "plazo_agotado_sin_informe_final"
    completo = (
        fuerza_solicitada is None and proceso.returncode == 0 and informe_final_en is not None
        and cierre["acuse_parada_en"] is not None
        and (fase == "sin_iniciar" or cierre["fin_receptor_en"] is not None)
        and (cierre["inicio_liberacion_en"] is None or cierre["liberacion_exitosa"] is True)
        and informe["inferencia"]["en_curso"] == 0
    )
    if fuerza_solicitada is not None:
        causa = "forzada" if salida_observada_en is not None else "salida_no_confirmada_tras_kill"
    elif proceso.returncode != 0:
        causa = "salida_con_error"
    elif informe_final_en is None:
        causa = "salida_sin_informe_final"
    else:
        causa = "cooperativa" if completo else "cierre_no_confirmado"
    cierre.update(
        motivo_solicitud=motivo_solicitud,
        estado_trabajador=estado_trabajador,
        solicitud_parada_en=solicitud_en,
        fase_al_solicitar_parada_observada=fase_solicitud,
        informe_final_en=informe_final_en,
        informe_final_recibido=informe_final_en is not None,
        codigo_salida=proceso.returncode,
        salida_observada_en=salida_observada_en,
        duracion_s=salida_observada_en - solicitud_en if salida_observada_en is not None else None,
        presupuesto_s=_GRACIA_CIERRE,
        completo=completo,
        causa_terminacion=causa,
        motivo_forzado=motivo_forzado,
    )
    for campo, valor in tuple(cierre.items()):
        if campo.endswith("_en"):
            cierre.pop(campo)
            cierre[campo.removesuffix("_en") + "_s_desde_inicio"] = valor - inicio if valor is not None else None
    informe["metricas_parciales"] = not completo or informe["estado"] in (
        "interrumpida", "error",
    )
    informe["cierre_forzado"] = fuerza_solicitada is not None
    informe["duracion_real_s"] = perf_counter() - inicio
    if (eventos := informe.get("eventos")) is not None:
        resumen, registros = eventos["resumen"], eventos["registros"]
        if registros is None:
            # Las instantáneas periódicas solo confirman los contadores recibidos.
            eventos["estado_informe"] = "sin_datos" if resumen is None else "parcial"
            informe["metricas_parciales"] = True
        else:
            eventos["estado_informe"] = "parcial" if informe["metricas_parciales"] else "completo"
            if estado_parada is not None and "detenida" in resumen["motivos_cierre"]:
                # El supervisor conoce el motivo de la solicitud hecha por stdin.
                motivos = resumen["motivos_cierre"]
                motivos[estado_parada] = motivos.get(estado_parada, 0) + motivos.pop("detenida")
                for evento in registros["cerrados"]:
                    if evento["motivo_cierre"] == "detenida":
                        evento["motivo_cierre"] = estado_parada
    if not mediciones_recibidas:
        for campo in ("recepcion", "inferencia", "detecciones", "conectividad", "totales_conciliados"):
            informe[campo] = None
    return informe


def _mostrar(informe: dict[str, Any]) -> None:
    print(f"Fuente: {informe['tipo_fuente'] or 'indeterminada'} | Estado: {informe['estado']}")
    print(f"Modelo: {informe['modelo']} | FPS objetivo: {informe['fps_objetivo']}")
    print(f"Tiempo total: {informe['duracion_real_s']:.3f} s")
    print(f"Inicialización del modelo (s): {informe['inicializacion_modelo_s']}")
    print(f"Intervalo de operación (s): {informe['duracion_operacion_s']}")
    titulos = {
        "recepcion": "Recepción", "inferencia": "Inferencia",
        "detecciones": "Detecciones acumuladas por fotograma", "conectividad": "Conectividad observable",
        "cierre": "Cierre",
    }
    for campo, titulo in titulos.items():
        print(f"{titulo}: {json.dumps(informe[campo], ensure_ascii=False)}")
    if (eventos := informe.get("eventos")) is not None:
        print(f"Informe de apariciones: {eventos['estado_informe']}")
        print(f"Eventos: {json.dumps(eventos['resumen'], ensure_ascii=False)}")
        print("Los eventos estiman apariciones en la fuente. Un mismo animal puede aparecer en varios eventos.")
        if eventos["capturas_habilitadas"]:
            print("La ausencia de detección humana no garantiza la ausencia real de personas.")
    print(f"Totales conciliados: {informe['totales_conciliados']}")
    if informe["metricas_parciales"]:
        print("Métricas parciales." + (" Cierre forzado del proceso." if informe["cierre_forzado"] else ""))
    if informe["error"]:
        print(f"Error: {informe['error']}", file=sys.stderr)


def main() -> int:
    argumentos = sys.argv[1:]
    parser = _parser()
    args = parser.parse_args(argumentos)
    if args.webcam is not None and args.webcam < 0:
        parser.error("--webcam requiere un índice no negativo.")
    if args.max_fotogramas is not None and args.max_fotogramas <= 0:
        parser.error("--max-fotogramas debe ser mayor que cero.")
    if args.guardar_capturas and not args.eventos:
        parser.error("--guardar-capturas requiere --eventos.")
    if args.salida_json is not None and args.salida_json.exists():
        parser.error("El archivo de salida JSON ya existe.")
    try:
        informe = _supervisar(args, argumentos)
        _mostrar(informe)
        if args.salida_json is not None:
            _exportar_json(args.salida_json, informe)
            print("Métricas JSON guardadas.")
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError):
        print("No se pudo iniciar la prueba o escribir el informe JSON.", file=sys.stderr)
        return 1
    if informe["estado"] == "error":
        return 1
    return 130 if informe["estado"] == "interrumpida" else 0


if __name__ == "__main__":
    raise SystemExit(main())
