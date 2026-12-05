"""Ejecuta la visión y la sincronización en procesos que pueden cerrarse por separado."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from threading import Event, Thread
from time import perf_counter
from typing import Any

from scripts.probar_camara import _configurar, _tipo_solicitado
from scripts.probar_integracion import _CambioTramo, _EventosIntegrados, _Sesion, _recibir
from src.camara import Fotograma
from src.capturas import ErrorCaptura
from src.cola_persistente import ColaPersistente, ErrorCola
from src.config import RAIZ_PROYECTO, Configuracion, ErrorConfiguracion, cargar_configuracion
from src.detector import DetectorAnimales, ErrorDetector, ResultadoDeteccion
from src.eventos import ActualizacionEventos, EventoAnimal
from src.monitoreo import MonitoreoEnVivo
from src.sincronizacion import Sincronizador
from src.supabase_cliente import ErrorSupabase, _PATRON_DISPOSITIVO, _texto_patron


PREFIJO = "ANIMALSENSE_METRICAS "
_INTERVALO_METRICAS = 2.0
_ESPERA_LECTOR = 11.0
_MOTIVOS_PARADA = {"detenida", "interrumpida", "limite_duracion"}
_ERRORES_PERSISTENCIA = (ErrorCola, ErrorSupabase, OSError)
Publicar = Callable[[dict[str, Any]], None]


def configurar(args: argparse.Namespace, *, vision: bool) -> Configuracion:
    """Carga el perfil con las variables que recibió el proceso."""
    perfil = (RAIZ_PROYECTO / args.config).resolve()
    if perfil.suffix.lower() not in (".yaml", ".yml"):
        raise ErrorConfiguracion("Selecciona un perfil YAML.")
    if vision:
        if args.video is not None and args.video.resolve().name.lower().startswith(".env"):
            raise ErrorConfiguracion("Selecciona un archivo de video local.")
        config = _configurar(args)
    else:
        config = cargar_configuracion(perfil, ruta_env=None)

    entorno = dict(config.entorno)
    dispositivo = entorno.get("DEVICE_ID", "")
    if not dispositivo and args.sincronizar:
        raise ErrorConfiguracion("Define el DEVICE_ID autorizado antes de habilitar la sincronización.")
    try:
        entorno["DEVICE_ID"] = _texto_patron(dispositivo or "local", "DEVICE_ID", _PATRON_DISPOSITIVO)
    except ErrorSupabase:
        raise ErrorConfiguracion("DEVICE_ID tiene un formato inválido.") from None
    almacenamiento = {**config.secciones["almacenamiento"], "sincronizar_con_supabase": args.sincronizar}
    capturas = dict(config.secciones["capturas"])
    for ruta, opciones, campo in (
        (args.directorio_cola, almacenamiento, "ruta_pendientes"),
        (args.directorio_capturas, capturas, "ruta_local"),
    ):
        if ruta is not None:
            carpeta = ruta.absolute()
            if carpeta.exists() and not carpeta.is_dir():
                raise ErrorConfiguracion("La ruta de salida debe señalar un directorio.")
            opciones[campo] = carpeta
    return Configuracion({**config.secciones, "almacenamiento": almacenamiento, "capturas": capturas}, entorno)


class _EventosPersistentes(_EventosIntegrados):
    """Aplica la misma asociación de capturas y persiste cada lote de cierres."""

    def __init__(self, config: Configuracion, fuente: str, guardar_capturas: bool, cola: ColaPersistente) -> None:
        super().__init__(config, fuente, guardar_capturas)
        self.cola = cola
        self.dispositivo = config.entorno["DEVICE_ID"]
        self.evidencias_activas: dict[str, dict[str, Any]] = {}
        self.total_capturas = 0
        self.total_cerrados = 0
        self.persistidos = 0
        self.recursos_nuevos = 0
        self.recursos_repetidos = 0
        self.fallo_local = False

    def _cerrar(self, eventos: tuple[EventoAnimal, ...], motivo: str) -> None:
        # La clase base mantiene las mismas reglas y genera el mismo formato de evento.
        super()._cerrar(eventos, motivo)
        cerrados = tuple(self.registros.values())
        self.registros.clear()
        self.total_cerrados += len(cerrados)
        try:
            if cerrados and not self.fallo_local:
                ids = {e["id_captura"] for e in cerrados if e["id_captura"] is not None}
                evidencias = (self.evidencias_activas[uuid] for uuid in sorted(ids))
                resultado = self.cola.encolar(self.dispositivo, cerrados, evidencias)
                self.persistidos += len(cerrados)
                self.recursos_nuevos += resultado["nuevos"]
                self.recursos_repetidos += resultado["repetidos"]
        except (ErrorCola, ErrorSupabase, OSError, KeyError):
            self.fallo_local = True
            raise ErrorCola("evento_no_confirmado_localmente", "No se confirmó la escritura local de eventos.") from None
        finally:
            activas = set(self.referencias.values())
            self.evidencias_activas = {uuid: dato for uuid, dato in self.evidencias_activas.items() if uuid in activas}

    def guardar(self, fotograma: Fotograma, resultado: ResultadoDeteccion, cambio: ActualizacionEventos) -> None:
        errores = self.errores_escritura
        super().guardar(fotograma, resultado, cambio)
        self.total_capturas += len(self.capturas)
        for captura in self.capturas:
            self.evidencias_activas[captura["id_captura"]] = captura
        self.capturas.clear()
        if self.errores_escritura != errores:
            raise ErrorCaptura("No se pudo escribir una evidencia local.")

    def resumen(self) -> dict[str, Any]:
        resumen = super().resumen()
        resumen["cerrados"] = self.total_cerrados
        resumen["confirmados_sin_cierre_registrado"] = self.gestor.total_confirmados - self.total_cerrados
        resumen["capturas"]["guardadas"] = self.total_capturas
        resumen["persistencia"] = {
            "eventos_confirmados_en_sqlite": self.persistidos,
            "eventos_cerrados_no_confirmados_en_sqlite": self.total_cerrados - self.persistidos,
            "recursos_nuevos": self.recursos_nuevos, "recursos_repetidos": self.recursos_repetidos,
            "fallo_local": self.fallo_local,
        }
        return resumen


def _estadisticas(cola: ColaPersistente) -> dict[str, Any] | None:
    try:
        return cola.estadisticas()
    except (ErrorCola, OSError):
        return None


def _error_vision(sesion: _Sesion, mensaje: str) -> None:
    sesion.detener("error", mensaje)
    with sesion.condicion:
        sesion.error = sesion.error or mensaje


def operar_vision(
    config: Configuracion, cola: ColaPersistente, sesion: _Sesion, publicar: Publicar, *,
    max_fotogramas: int | None = None, monitoreo_en_vivo: bool = False,
) -> None:
    """Procesa la ranura más reciente y cierra eventos con una única instancia de detección."""
    inicio = perf_counter()
    eventos = None
    receptor = None
    monitoreo = None
    siguiente_informe = inicio
    lista = False
    fin_operacion = None

    def informar(*, final: bool = False) -> None:
        sesion.resumen_eventos = eventos.resumen() if eventos is not None else None
        informe = sesion.informe(final=final)
        if final and sesion.inicio_operacion is not None and fin_operacion is not None:
            duracion = fin_operacion - sesion.inicio_operacion
            informe["duracion_operacion_s"] = duracion
            for campo, total in (("recepcion", sesion.recibidos), ("inferencia", sesion.exitosas)):
                informe[campo]["fps"] = total / duracion if duracion > 0 else None
        informe.update(listo=lista, cola=_estadisticas(cola), muestra_en=perf_counter(),
                       monitoreo_en_vivo=monitoreo_en_vivo)
        publicar(informe)

    try:
        sesion.tipo_fuente = config.secciones["camara"]["tipo_fuente"]
        sesion.modelo = config.secciones["modelo"]["ruta_pesos"].name
        fps = config.secciones["camara"]["fps_procesamiento"]
        sesion.fps_objetivo = fps
        eventos = _EventosPersistentes(config, sesion.tipo_fuente, sesion.capturas_habilitadas, cola)
        if monitoreo_en_vivo and not sesion.cancelar.is_set():
            try:
                monitoreo = MonitoreoEnVivo(sesion)
            except OSError:
                _error_vision(sesion, "No se pudo abrir el puerto local de monitoreo. Comprueba si está ocupado.")
                return
            sesion.al_perder_lectura = monitoreo.invalidar
        detector = DetectorAnimales(config)
        sesion.inicializacion_modelo_s = perf_counter() - inicio
        if sesion.cancelar.is_set():
            return
        lista = True
        sesion.inicio_operacion = perf_counter()
        receptor = Thread(target=_recibir, args=(config, sesion), daemon=True)
        receptor.start()
        informar()
        siguiente = 0.0
        while (seleccion := sesion.tomar(siguiente, eventos.tramo)) is not None:
            if isinstance(seleccion, _CambioTramo):
                eventos.cambiar_tramo(seleccion.numero)
            else:
                fotograma, comienzo = seleccion.fotograma, seleccion.inicio
                siguiente = comienzo + 1 / fps
                try:
                    resultado = detector.detectar(fotograma.imagen)
                except Exception:
                    with sesion.condicion:
                        sesion.fallidas += 1
                    _error_vision(sesion, "Falló una inferencia. Se cerrarán las apariciones confirmadas.")
                    break
                sesion.registrar_resultado(resultado, comienzo)
                if monitoreo is not None:
                    monitoreo.publicar(seleccion, resultado)
                eventos.cambiar_tramo(seleccion.tramo)
                cambio = eventos.observar(fotograma, resultado)
                eventos.guardar(fotograma, resultado, cambio)
                if sesion.intentos == max_fotogramas:
                    sesion.detener("limite_fotogramas")
            if perf_counter() >= siguiente_informe:
                informar()
                siguiente_informe = perf_counter() + _INTERVALO_METRICAS
    except _ERRORES_PERSISTENCIA:
        _error_vision(sesion, "Falló la persistencia local. Se detuvo la adquisición. Revisa SQLite y el espacio disponible.")
    except ErrorCaptura:
        _error_vision(sesion, "Falló la escritura de una captura. Se intentará conservar el evento sin esa evidencia.")
    except ErrorDetector:
        _error_vision(sesion, "No se pudo inicializar el detector.")
    except Exception:
        _error_vision(sesion, "El procesamiento local no pudo continuar.")
    finally:
        fin_operacion = perf_counter()
        sesion.detener("detenida")
        if eventos is not None:
            with sesion.condicion:
                tramo, motivo = sesion.tramo, sesion.estado
            try:
                eventos.cambiar_tramo(tramo)
            except _ERRORES_PERSISTENCIA:
                _error_vision(sesion, "No se confirmó la persistencia local al cerrar el tramo.")
            try:
                eventos.finalizar(motivo)
            except _ERRORES_PERSISTENCIA:
                _error_vision(sesion, "No se confirmó la persistencia local al cerrar la operación.")
        if receptor is not None:
            receptor.join(timeout=_ESPERA_LECTOR)
        if monitoreo is not None:
            monitoreo.cerrar()
        informar(final=receptor is None or (not receptor.is_alive() and sesion.liberacion_exitosa is not False))


def operar_sincronizacion(
    config: Configuracion, cola: ColaPersistente, detener: Event, publicar: Publicar, *,
    capturas_autorizadas: tuple[str, ...] = (),
) -> None:
    """Sincroniza en lotes y publica métricas agregadas de la cola y sus intentos."""
    trabajador = Sincronizador(cola, config, autorizar_evidencias=bool(capturas_autorizadas),
                                capturas_autorizadas=capturas_autorizadas)
    resultados: Counter[str] = Counter()
    errores: Counter[str] = Counter()
    recuperados = 0
    estado = "detenido"

    def informar(final: bool) -> None:
        publicar({"estado": estado if final else "en_curso", "final": final, "recuperados": recuperados,
                  "resultados": dict(resultados), "errores": dict(errores), "muestra_en": perf_counter(),
                  "cola": _estadisticas(cola)})

    try:
        while not detener.is_set():
            lote = trabajador.ejecutar_lote(detener)
            resultados.update(lote.resultados)
            errores.update(lote.errores)
            recuperados += lote.recuperados
            if lote.estado in ("pausada", "deshabilitado"):
                estado = lote.estado
                break
            informar(False)
            detener.wait(_INTERVALO_METRICAS)
    except Exception:
        estado = "error"
        errores["fallo_trabajador"] += 1
    finally:
        informar(True)


def ejecutar_hijo(modo: str, argumentos: list[str]) -> None:
    """Recibe la orden de parada por stdin y emite métricas sanitizadas."""
    from main import crear_parser

    args = crear_parser().parse_args(argumentos)
    vision = modo == "vision"
    sesion = _Sesion(_tipo_solicitado(args), True, args.guardar_capturas) if vision else None
    detener = Event()

    def publicar(informe: dict[str, Any]) -> None:
        print(PREFIJO + json.dumps(informe, ensure_ascii=True, allow_nan=False), flush=True)

    def esperar_parada() -> None:
        motivo = sys.stdin.readline().strip()
        if sesion is not None:
            sesion.detener(motivo if motivo in _MOTIVOS_PARADA else "detenida")
        detener.set()

    Thread(target=esperar_parada, daemon=True).start()
    try:
        config = configurar(args, vision=vision)
        cola = ColaPersistente.desde_configuracion(config)
        if sesion is not None:
            operar_vision(config, cola, sesion, publicar, max_fotogramas=args.max_fotogramas,
                          monitoreo_en_vivo=args.monitoreo_en_vivo)
        else:
            if args.reanudar_sincronizacion and not detener.is_set():
                cola.reanudar(config.entorno["DEVICE_ID"])
            operar_sincronizacion(config, cola, detener,
                                  publicar, capturas_autorizadas=tuple(dict.fromkeys(args.autorizar_captura)))
    except ErrorConfiguracion:
        publicar({"estado": "error", "error": "Perfil, fuente de video o DEVICE_ID inválido o incompleto.", "final": True})
    except Exception:
        publicar({"estado": "error", "error": "No se pudo abrir la cola o completar la operación local.", "final": True})
