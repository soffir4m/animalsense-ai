"""Procesa lotes de la cola local con el cliente idempotente de Supabase."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from math import isfinite, ldexp
from threading import Event
from typing import Protocol

from .cola_persistente import ColaPersistente, RecursoReclamado
from .config import Configuracion
from .supabase_cliente import CapturaPreparada, ClienteSupabase, ErrorEnvio, ErrorSupabase, EventoPreparado, _texto_patron


# Guardar solo códigos conocidos. Los mensajes del cliente o del proveedor nunca llegan a SQLite.
_PAUSAS = frozenset({
    "credenciales_invalidas", "permiso_denegado", "dispositivo_no_visible", "dispositivo_incorrecto",
    "dispositivo_inactivo", "usuario_no_autorizado", "variables_faltantes", "clave_invalida",
    "url_invalida", "dispositivo_invalido", "deshabilitado", "bucket_invalido",
})
_CODIGOS = _PAUSAS | frozenset({
    "conexion", "sesion", "consulta", "registro", "storage_no_confirmado", "referencia_no_confirmada",
    "objeto_no_confirmado", "registro_no_confirmado", "respuesta_invalida", "autenticacion", "inicializacion",
    "objeto_incompatible", "registro_incompatible", "captura_incompatible", "captura_incoherente", "captura_ausente",
    "datos_invalidos", "restriccion_sql", "storage_rechazado", "privacidad", "ruta_no_autorizada",
    "archivo_ausente", "archivo_modificado", "archivo_no_legible", "archivo_grande", "png_invalido", "fecha_invalida",
    "json_invalido", "uuid_invalido",
    "recortes_no_admitidos", "evidencias_no_autorizadas", "confirmacion_invalida",
})


class _ClienteEnvio(Protocol):
    def iniciar_sesion(self) -> None: ...
    def verificar_sesion(self) -> None: ...
    def consultar_dispositivo(self) -> None: ...
    def cerrar_sesion(self) -> None: ...
    def enviar_captura(self, captura: CapturaPreparada, *, autorizar_evidencias: bool) -> str: ...
    def enviar_evento(
        self, evento: EventoPreparado, captura: CapturaPreparada | None, *, autorizar_evidencias: bool,
    ) -> dict[str, str | None]: ...


@dataclass
class ResultadoLote:
    """Resumen del lote sin datos del dispositivo, capturas ni credenciales."""

    estado: str = "procesado"
    recuperados: int = 0
    resultados: Counter[str] = field(default_factory=Counter)
    errores: Counter[str] = field(default_factory=Counter)


class Sincronizador:
    """Trabajador síncrono que el consumidor ejecuta fuera del flujo de visión."""

    def __init__(
        self, cola: ColaPersistente, configuracion: Configuracion, *, autorizar_evidencias: bool = False,
        lote_maximo: int = 20, espera_maxima: float = 300,
        crear_cliente: Callable[[], _ClienteEnvio] | None = None,
        capturas_autorizadas: tuple[str, ...] | None = None,
    ) -> None:
        if type(lote_maximo) is not int or lote_maximo <= 0 or not isfinite(espera_maxima) or espera_maxima <= 0:
            raise ValueError("El tamaño del lote y la espera máxima deben ser positivos.")
        self.cola = cola
        self.dispositivo = _texto_patron(configuracion.entorno.get("DEVICE_ID"), "DEVICE_ID", r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
        opciones = configuracion.secciones["almacenamiento"]
        self._max_reintentos = opciones["reintentos_maximos"]
        self._intervalo = opciones["intervalo_reintentos_segundos"]
        self._habilitado = crear_cliente is not None or opciones["sincronizar_con_supabase"]
        self._crear_cliente = crear_cliente or (lambda: ClienteSupabase(configuracion))
        self._lote_maximo = lote_maximo
        self._espera_maxima = espera_maxima
        self._autorizar_evidencias = autorizar_evidencias is True
        self._capturas_autorizadas = capturas_autorizadas

    def _espera_reintento(self, numero: int) -> float:
        try:
            return min(self._espera_maxima, ldexp(self._intervalo, numero - 1))
        except OverflowError:
            return self._espera_maxima

    def _preparar(self, recurso: RecursoReclamado) -> tuple[EventoPreparado | None, CapturaPreparada | None]:
        datos = recurso.datos
        if recurso.tipo == "captura":
            return None, self.cola._preparar_captura_guardada(datos)
        evento = EventoPreparado(datos["fila"], datos["primera"], datos["ultima"],
                                 tuple(datos["observaciones"]), datos["tiempo_bloqueo"])
        captura = None if recurso.datos_captura is None else self.cola._preparar_captura_guardada(recurso.datos_captura)
        return evento, captura

    def _enviar(
        self, cliente: _ClienteEnvio, evento: EventoPreparado | None, captura: CapturaPreparada | None,
    ) -> None:
        if evento is None and captura is not None:
            estado = cliente.enviar_captura(captura, autorizar_evidencias=self._autorizar_evidencias)
            aceptado = estado in ("registrada", "reutilizada")
        elif evento is not None:
            respuesta = cliente.enviar_evento(evento, captura, autorizar_evidencias=self._autorizar_evidencias)
            aceptado = (
                isinstance(respuesta, dict) and respuesta.get("evento") in ("registrado", "reutilizado")
                and (respuesta.get("captura") in ("registrada", "reutilizada") if captura is not None
                     else "captura" in respuesta and respuesta["captura"] is None)
            )
        else:
            aceptado = False
        if not aceptado:
            raise ErrorEnvio("confirmacion_invalida", "El cliente no confirmó el recurso.", "fallo_recuperable")

    def _fallo(self, recurso: RecursoReclamado, error: ErrorSupabase, *, inicializando: bool) -> tuple[str, str]:
        codigo = error.codigo if error.codigo in _CODIGOS else "error_cliente"
        clasificacion = ClienteSupabase.clasificar_error(error)
        pausa = codigo in _PAUSAS
        if pausa:
            self.cola._resolver(recurso, "reintento", codigo, espera=0, pausar=True, nuevo_ciclo=True)
            return "reintento", codigo
        if clasificacion == "fallo_recuperable" or (inicializando and codigo in ("autenticacion", "inicializacion")):
            agotado = recurso.intentos_ciclo > self._max_reintentos
            espera = self._espera_maxima if agotado else self._espera_reintento(recurso.intentos_ciclo)
            self.cola._resolver(recurso, "reintento", codigo, espera=espera, nuevo_ciclo=agotado)
            return "reintento", codigo
        estado = "conflicto" if clasificacion == "conflicto" else "rechazado"
        self.cola._resolver(recurso, estado, codigo)
        return estado, codigo

    def ejecutar_lote(self, detener: Event | None = None) -> ResultadoLote:
        """Recupera intentos abandonados y procesa un lote con una sesión como máximo."""
        resultado = ResultadoLote()
        if not self._habilitado:
            resultado.estado = "deshabilitado"
            return resultado
        with self.cola._turno() as adquirido:
            if not adquirido:
                resultado.estado = "ocupada"
                return resultado
            resultado.recuperados = self.cola._recuperar(self.dispositivo)
            pausa = self.cola._pausa(self.dispositivo)
            if pausa is not None:
                resultado.estado = "pausada"
                resultado.errores[pausa] += 1
                return resultado
            cliente = None
            try:
                for _ in range(self._lote_maximo):
                    if detener is not None and detener.is_set():
                        break
                    recurso = self.cola._reclamar(self.dispositivo, self._autorizar_evidencias, self._capturas_autorizadas)
                    if recurso is None:
                        break
                    inicializando = False
                    try:
                        evento, captura = self._preparar(recurso)
                        if cliente is None:
                            inicializando = True
                            cliente = self._crear_cliente()
                            cliente.iniciar_sesion()
                            cliente.verificar_sesion()
                            cliente.consultar_dispositivo()
                            inicializando = False
                        self._enviar(cliente, evento, captura)
                    except ErrorSupabase as error:
                        estado, codigo = self._fallo(recurso, error, inicializando=inicializando)
                        resultado.resultados[estado] += 1
                        resultado.errores[codigo] += 1
                        if codigo in _PAUSAS:
                            resultado.estado = "pausada"
                            break
                        if inicializando or codigo in ("conexion", "sesion"):
                            break  # Otra ejecución abre una sesión nueva sin agotar otras operaciones.
                    else:
                        self.cola._resolver(recurso, "sincronizado")
                        resultado.resultados["sincronizado"] += 1
            finally:
                if cliente is not None:
                    try:
                        cliente.cerrar_sesion()
                    except ErrorSupabase:
                        resultado.errores["cierre"] += 1
        return resultado

    def ejecutar_continuamente(self, detener: Event, *, sondeo_segundos: float = 2) -> None:
        """Vuelve a consultar los vencimientos hasta cancelación o pausa administrativa."""
        if not isfinite(sondeo_segundos) or sondeo_segundos <= 0:
            raise ValueError("El intervalo de consulta debe ser positivo.")
        while not detener.is_set():
            resultado = self.ejecutar_lote(detener)
            if resultado.estado in ("pausada", "deshabilitado") or detener.wait(sondeo_segundos):
                break
