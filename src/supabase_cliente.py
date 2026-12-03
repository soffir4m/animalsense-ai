"""Autenticación, diagnóstico y envío de registros a Supabase."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from sys import float_info
from time import time
from types import MappingProxyType
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit
from uuid import UUID
from zlib import crc32

from httpx import Client as ClienteHTTP, RequestError
from supabase import (
    AuthApiError,
    AuthInvalidCredentialsError,
    AuthRetryableError,
    ClientOptions,
    PostgrestAPIError,
    create_client,
)
from supabase_auth.types import Session
from storage3.exceptions import StorageApiError

from .config import Configuracion, ErrorConfiguracion, _SUPABASE_REQUERIDAS, _validar_url
from .eventos import EventoAnimal

_T = TypeVar("_T")
_MENSAJES_OPERACION = {
    "inicializacion": "No se pudo inicializar el SDK de Supabase.",
    "autenticacion": "Supabase no pudo autenticar al dispositivo.",
    "sesion": "Supabase no pudo verificar o renovar la sesión.",
    "consulta": "No se pudo completar la consulta de Supabase.",
    "registro": "No se pudo confirmar el registro en PostgreSQL.",
    "cierre": "No se pudo confirmar el cierre de la sesión de diagnóstico.",
}
_PATRON_DISPOSITIVO = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_PATRON_UUID = r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_CATEGORIAS = ("principal", "otra_especie")
_REVISIONES = ("aceptacion_automatica", "revision_humana")
_MOTIVOS_CIERRE = (
    "tolerancia_ausencia", "desconexion", "fin_video", "detenida",
    "limite_duracion", "limite_fotogramas", "interrumpida", "error",
)
_BLOQUEOS = (
    "omitida_por_presencia_humana", "omitida_por_privacidad_indeterminada",
    "omitida_sin_animales", "almacenamiento_desactivado",
)
_BUCKET_CAPTURAS = "animal-captures"
_MAX_PNG = 5_000_000
_MAX_METADATOS = 1_000_000
_MAX_PIXELES_PNG = 32_000_000
_INT_MAX = 2**31 - 1
_BIGINT_MAX = 2**63 - 1
_COLUMNAS_UUID = frozenset({"id_evento", "id_captura"})
_COLUMNAS_FECHA = frozenset({
    "fecha_inicio", "fecha_fin", "fecha_ultimo_bloqueo", "fecha_observacion", "fecha_guardado",
})
_COLUMNAS_BOOLEANAS = frozenset({"confirmado", "coincidencia_presencia_humana", "presencia_humana_detectada"})
_COLUMNAS_ENTERAS = {
    "tramo": (1, _INT_MAX), "ancho": (1, _INT_MAX), "alto": (1, _INT_MAX),
    "numero_fotograma": (1, _BIGINT_MAX), "cantidad_observaciones": (2, _INT_MAX),
    "cantidad_recortes": (0, _INT_MAX),
}
_COLUMNAS_DOBLES = {
    "duracion_observada_segundos": float_info.max, "confianza_promedio": 1.0, "confianza_maxima": 1.0,
}
EstadoEnvio = Literal["exito", "fallo_recuperable", "conflicto", "rechazo_permanente"]


class ErrorSupabase(RuntimeError):
    """Error del cliente con un código estable y un mensaje apto para mostrar."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


class ErrorEnvio(ErrorSupabase):
    """Fallo de envío clasificado para un futuro mecanismo de reintentos."""

    def __init__(
        self, codigo: str, mensaje: str, estado: EstadoEnvio = "rechazo_permanente", *,
        campos_incompatibles: tuple[str, ...] = (),
    ) -> None:
        super().__init__(codigo, mensaje)
        self.estado = estado
        self.campos_incompatibles = campos_incompatibles


def _llamar(fase: str, operacion: Callable[[], _T]) -> _T:
    """Traduce errores del SDK sin conservar sus mensajes ni encadenarlos."""
    try:
        return operacion()
    except (AuthRetryableError, RequestError):
        fallo = ErrorSupabase("conexion", "No se pudo comunicar con Supabase. Revisa la red e intenta de nuevo.")
    except AuthInvalidCredentialsError:
        fallo = ErrorSupabase("credenciales_invalidas", "Supabase rechazó las credenciales del dispositivo.")
    except AuthApiError as error:
        if fase == "autenticacion" and error.code == "invalid_credentials":
            fallo = ErrorSupabase("credenciales_invalidas", "Supabase rechazó las credenciales del dispositivo.")
        else:
            fallo = ErrorSupabase(fase, _MENSAJES_OPERACION[fase])
    except PostgrestAPIError as error:
        if error.code == "42501":
            fallo = ErrorSupabase("permiso_denegado", "Supabase denegó el permiso para la operación.")
        elif error.code in ("PGRST301", "PGRST302", "PGRST303"):
            fallo = ErrorSupabase("sesion", _MENSAJES_OPERACION["sesion"])
        elif fase == "registro" and error.code in ("23502", "23503", "23514", "22003", "22P02"):
            fallo = ErrorEnvio("restriccion_sql", "PostgreSQL rechazó el registro por una restricción de datos.")
        else:
            fallo = ErrorSupabase(fase, _MENSAJES_OPERACION[fase])
    except Exception:
        fallo = ErrorSupabase(fase, _MENSAJES_OPERACION[fase])
    raise fallo


def _objeto(valor: Any, campo: str) -> Mapping[str, Any]:
    if not isinstance(valor, Mapping):
        raise ErrorEnvio("datos_invalidos", f"{campo} debe contener un objeto.")
    return valor


def _uuid(valor: Any, campo: str) -> str:
    if not isinstance(valor, str) or not re.fullmatch(_PATRON_UUID, valor):
        raise ErrorEnvio("uuid_invalido", f"{campo} debe ser un UUID válido.")
    return UUID(valor).hex


def _texto_patron(valor: Any, campo: str, patron: str) -> str:
    if not isinstance(valor, str) or not re.fullmatch(patron, valor):
        raise ErrorEnvio("datos_invalidos", f"{campo} tiene un formato no admitido.")
    return valor


def _entero(valor: Any, campo: str, minimo: int = 1, maximo: int = _INT_MAX) -> int:
    if type(valor) is not int or not minimo <= valor <= maximo:
        raise ErrorEnvio("datos_invalidos", f"{campo} está fuera del intervalo permitido.")
    return valor


def _numero(valor: Any, campo: str, maximo: float = float("inf")) -> float:
    if type(valor) not in (int, float) or not 0 <= valor <= min(maximo, float_info.max):
        raise ErrorEnvio("datos_invalidos", f"{campo} debe ser un número finito en el intervalo permitido.")
    return float(valor)


def _valor(valor: Any, campo: str, admitidos: tuple[str, ...]) -> str:
    if valor not in admitidos:
        raise ErrorEnvio("datos_invalidos", f"{campo} tiene un valor no admitido.")
    return valor


def _fecha(valor: Any, campo: str) -> datetime | None:
    if valor is None:
        return None
    try:
        if isinstance(valor, str):
            fecha = datetime.fromisoformat(valor)
            if fecha.utcoffset() is not None:
                return fecha
    except (ValueError, OverflowError):
        pass
    raise ErrorEnvio("fecha_invalida", f"{campo} debe ser una fecha ISO 8601 con zona horaria.")


def _valor_columna(campo: str, valor: Any) -> str | datetime | int | float | bool | None:
    """Interpreta la representación JSON según el tipo de la columna."""
    if valor is None:
        return None
    if campo in _COLUMNAS_UUID:
        return _uuid(valor, campo)
    if campo in _COLUMNAS_FECHA:
        # fromisoformat truncaría los dígitos que exceden la precisión de timestamptz.
        if isinstance(valor, str) and any(f[6:].strip("0") for f in re.findall(r"[.,]([0-9]+)", valor)):
            raise ErrorEnvio("fecha_invalida", "La fecha excede la precisión de un microsegundo.")
        return _fecha(valor, campo)
    if campo in _COLUMNAS_DOBLES:
        return _numero(valor, campo, _COLUMNAS_DOBLES[campo])
    if campo in _COLUMNAS_ENTERAS:
        # Las representaciones JSON con decimal solo son inequívocas en el rango seguro de binary64.
        if type(valor) is float and valor.is_integer() and abs(valor) < 2**53:
            valor = int(valor)
        return _entero(valor, campo, *_COLUMNAS_ENTERAS[campo])
    if campo in _COLUMNAS_BOOLEANAS:
        if type(valor) is bool:
            return valor
    elif isinstance(valor, str):
        return valor
    raise ErrorEnvio("tipo_incompatible", "Una columna tiene un tipo incompatible con el esquema.")


def _objeto_json(contenido: bytes) -> Mapping[str, Any]:
    def unicos(pares: list[tuple[str, Any]]) -> dict[str, Any]:
        objeto = dict(pares)
        if len(objeto) != len(pares):
            raise ValueError
        return objeto

    def rechazar_constante(_: str) -> None:
        raise ValueError

    try:
        return _objeto(json.loads(contenido, object_pairs_hook=unicos, parse_constant=rechazar_constante), "JSON")
    except (ValueError, UnicodeError, RecursionError):
        raise ErrorEnvio("json_invalido", "El JSON contiene datos inválidos o claves repetidas.") from None


@dataclass(frozen=True)
class EventoPreparado:
    """Evento validado y datos locales para vincular la evidencia."""

    fila: Mapping[str, Any]
    primera: float
    ultima: float
    observaciones: tuple[Mapping[str, Any], ...] = field(repr=False)
    tiempo_bloqueo: float | None


@dataclass(frozen=True)
class _ImagenPreparada:
    relativa: str
    clave: str
    huella: str


@dataclass(frozen=True)
class CapturaPreparada:
    """Captura validada con huellas locales y sus claves de Storage."""

    fila: Mapping[str, Any]
    directorio: Path = field(repr=False)
    tiempo: float
    metadatos: str
    huella_metadatos: str
    imagenes: tuple[_ImagenPreparada, ...]
    detecciones: tuple[Mapping[str, Any], ...] = field(repr=False)


def _leer_evidencia(directorio: Path, relativa: str, limite: int) -> bytes:
    # Los nombres relativos llegan de la lista fija, nunca directamente del informe.
    ruta = directorio / relativa
    try:
        for componente in (*reversed(ruta.parents), ruta):
            info = componente.lstat()
            reanalisis = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            if stat.S_ISLNK(info.st_mode) or reanalisis:
                raise ErrorEnvio("ruta_no_autorizada", "La ruta de captura contiene un enlace o punto de reanálisis.")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or ruta.resolve(strict=True) != ruta:
            raise ErrorEnvio("ruta_no_autorizada", "La evidencia debe ser un archivo regular de la captura.")
        if info.st_size > limite:
            raise ErrorEnvio("archivo_grande", "Un archivo de la captura excede el límite permitido.")
        with ruta.open("rb") as archivo:
            abierto = os.fstat(archivo.fileno())
            if not os.path.samestat(info, abierto):
                raise ErrorEnvio("archivo_modificado", "Un archivo de captura cambió durante la validación.")
            contenido = archivo.read(limite + 1)
        if len(contenido) > limite:
            raise ErrorEnvio("archivo_grande", "Un archivo de la captura excede el límite permitido.")
    except FileNotFoundError:
        raise ErrorEnvio("archivo_ausente", "Falta un archivo requerido de la captura.") from None
    except ErrorEnvio:
        raise
    except (OSError, RuntimeError):
        raise ErrorEnvio("archivo_no_legible", "No se pudo leer un archivo de la captura.") from None
    return contenido


def _validar_png(contenido: bytes, ancho: int, alto: int) -> None:
    if (
        len(contenido) < 45 or contenido[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        or int.from_bytes(contenido[16:20], "big") != ancho
        or int.from_bytes(contenido[20:24], "big") != alto
        or ancho * alto > _MAX_PIXELES_PNG
        or not contenido.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")
    ):
        raise ErrorEnvio("png_invalido", "La evidencia no es un PNG válido con las dimensiones indicadas.")
    datos = memoryview(contenido)
    offset = 8
    while offset + 12 <= len(datos):
        tamano = int.from_bytes(datos[offset:offset + 4], "big")
        fin = offset + tamano + 12
        if fin > len(datos) or crc32(datos[offset + 4:fin - 4]) != int.from_bytes(datos[fin - 4:fin], "big"):
            raise ErrorEnvio("png_invalido", "Una sección del PNG está dañada.")
        if datos[offset + 4:offset + 8] == b"IEND" and fin != len(datos):
            raise ErrorEnvio("png_invalido", "El PNG contiene datos después de su sección final.")
        offset = fin
    if offset != len(datos):
        raise ErrorEnvio("png_invalido", "El PNG contiene una sección incompleta.")
    import cv2
    import numpy as np

    try:
        imagen = cv2.imdecode(np.frombuffer(contenido, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    except cv2.error:
        imagen = None
    if imagen is None or imagen.shape[:2] != (alto, ancho):
        raise ErrorEnvio("png_invalido", "OpenCV no pudo decodificar el PNG de la captura.")


class ClienteSupabase:
    """Cliente síncrono para una sesión del dispositivo, con tokens en memoria."""

    @staticmethod
    def validar_configuracion(configuracion: Configuracion, *, diagnostico: bool = False) -> None:
        """Valida la habilitación y los valores entregados por el cargador central."""
        if not configuracion.secciones["almacenamiento"]["sincronizar_con_supabase"] and not diagnostico:
            raise ErrorSupabase("deshabilitado", "El perfil tiene Supabase deshabilitado.")
        entorno = configuracion.entorno
        faltantes = [nombre for nombre in (*_SUPABASE_REQUERIDAS, "DEVICE_ID") if not entorno.get(nombre, "").strip()]
        if faltantes:
            raise ErrorSupabase("variables_faltantes", f"Faltan variables de entorno requeridas: {', '.join(faltantes)}.")

        try:
            _validar_url(entorno, "SUPABASE_URL", ("https",))
        except ErrorConfiguracion:
            raise ErrorSupabase("url_invalida", "SUPABASE_URL debe ser la URL base HTTPS del proyecto.") from None
        url = urlsplit(entorno["SUPABASE_URL"])
        if url.username is not None or url.password is not None or url.path not in ("", "/") or url.query or url.fragment:
            raise ErrorSupabase("url_invalida", "SUPABASE_URL debe ser la URL base HTTPS del proyecto.")
        if not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", entorno["SUPABASE_PUBLISHABLE_KEY"]):
            raise ErrorSupabase("clave_invalida", "SUPABASE_PUBLISHABLE_KEY debe contener una clave sb_publishable_.")
        if not re.fullmatch(_PATRON_DISPOSITIVO, entorno["DEVICE_ID"]):
            raise ErrorSupabase("dispositivo_invalido", "DEVICE_ID debe coincidir con el identificador del inventario.")

    def __init__(self, configuracion: Configuracion, *, diagnostico: bool = False) -> None:
        self.validar_configuracion(configuracion, diagnostico=diagnostico)
        self._entorno = configuracion.entorno
        self._usuario_id: str | None = None
        self._dispositivo_autorizado = False
        self._cerrado = False
        self._capturas_verificadas: dict[str, tuple[Mapping[str, Any], tuple[_ImagenPreparada, ...]]] = {}
        self._http = _llamar("inicializacion", lambda: ClienteHTTP(timeout=10.0, follow_redirects=False))
        try:
            self._cliente = _llamar("inicializacion", lambda: create_client(
                self._entorno["SUPABASE_URL"], self._entorno["SUPABASE_PUBLISHABLE_KEY"],
                options=ClientOptions(persist_session=False, auto_refresh_token=False, httpx_client=self._http),
            ))
        except BaseException:
            try:
                _llamar("cierre", self._http.close)
            except ErrorSupabase:
                pass
            raise

    def iniciar_sesion(self) -> None:
        """Autentica con la cuenta del dispositivo y comprueba la identidad devuelta."""
        if self._cerrado or self._usuario_id is not None:
            raise ErrorSupabase("autenticacion", "Usa una instancia nueva para iniciar otra sesión.")
        respuesta = _llamar("autenticacion", lambda: self._cliente.auth.sign_in_with_password({
            "email": self._entorno["SUPABASE_DEVICE_EMAIL"],
            "password": self._entorno["SUPABASE_DEVICE_PASSWORD"],
        }))
        usuario = respuesta.user
        sesion = respuesta.session
        if usuario is None or not usuario.id or sesion is None or not sesion.access_token or sesion.user.id != usuario.id:
            raise ErrorSupabase("autenticacion", "Supabase no devolvió una sesión para el usuario autenticado.")
        self._usuario_id = usuario.id

    def _sesion_vigente(self) -> Session:
        if self._usuario_id is None:
            raise ErrorSupabase("sesion", "Inicia sesión antes de consultar Supabase.")
        # El SDK renueva la sesión bajo demanda, incluso con el temporizador desactivado.
        sesion = _llamar("sesion", self._cliente.auth.get_session)
        if (
            sesion is None or not sesion.access_token or sesion.expires_at is None
            or sesion.expires_at <= time() or sesion.user.id != self._usuario_id
        ):
            raise ErrorSupabase("sesion", "La sesión está ausente, vencida o pertenece a otro usuario.")
        return sesion

    def verificar_sesion(self) -> None:
        """Comprueba ante Supabase Auth que el token identifica al mismo usuario."""
        sesion = self._sesion_vigente()
        respuesta = _llamar("sesion", lambda: self._cliente.auth.get_user(sesion.access_token))
        if respuesta is None or respuesta.user is None or respuesta.user.id != self._usuario_id:
            raise ErrorSupabase("sesion", "Supabase Auth no confirmó la identidad de la sesión.")

    def _consultar(
        self, tabla: str, columnas: str, *, limite: int, filtrar_dispositivo: bool = True,
        identificador: tuple[str, str] | None = None,
        filtros_dobles: tuple[tuple[str, float], ...] = (),
    ) -> list[dict[str, Any]]:
        self._sesion_vigente()
        if type(limite) is not int or limite < 1:
            raise ErrorSupabase("limite_invalido", "El límite de consulta debe ser un entero positivo.")

        def ejecutar() -> Any:
            consulta = self._cliente.table(tabla).select(columnas)
            if filtrar_dispositivo:
                consulta = consulta.eq("id_dispositivo", self._entorno["DEVICE_ID"])
            if identificador is not None:
                consulta = consulta.eq(*identificador)
            for filtro in filtros_dobles:
                consulta = consulta.eq(*filtro)
            return consulta.limit(limite).execute().data

        filas = _llamar("consulta", ejecutar)
        if not isinstance(filas, list) or any(not isinstance(fila, dict) for fila in filas):
            raise ErrorSupabase("respuesta_invalida", "Supabase no devolvió una lista de filas válida.")
        return filas

    def consultar_dispositivo(self) -> None:
        """Comprueba que DEVICE_ID sea visible, esté activo y pertenezca a la sesión."""
        self._dispositivo_autorizado = False
        filas = self._consultar("dispositivos", "id_dispositivo,activo,usuario_autorizado", limite=1)
        if not filas:
            raise ErrorSupabase(
                "dispositivo_no_visible",
                "RLS no devolvió un dispositivo para DEVICE_ID. Verifica su registro, estado y cuenta asociada.",
            )
        dispositivo = filas[0]
        if dispositivo.get("id_dispositivo") != self._entorno["DEVICE_ID"]:
            raise ErrorSupabase("dispositivo_incorrecto", "Supabase devolvió un dispositivo distinto de DEVICE_ID.")
        if dispositivo.get("activo") is not True:
            raise ErrorSupabase("dispositivo_inactivo", "El dispositivo devuelto no está activo.")
        if dispositivo.get("usuario_autorizado") != self._usuario_id:
            raise ErrorSupabase("usuario_no_autorizado", "El dispositivo no está asociado al usuario de la sesión.")
        self._dispositivo_autorizado = True

    def _exigir_dispositivo_autorizado(self) -> None:
        if not self._dispositivo_autorizado:
            raise ErrorSupabase("dispositivo_no_verificado", "Comprueba primero la autorización del dispositivo.")

    def consultar_eventos(self, limite: int = 5) -> list[dict[str, Any]]:
        """Devuelve una muestra limitada de eventos visibles del dispositivo."""
        self._exigir_dispositivo_autorizado()
        return self._consultar("eventos", "id_evento,especie_predominante,estado_revision", limite=limite)

    def consultar_capturas(self, limite: int = 5) -> list[dict[str, Any]]:
        """Devuelve una muestra de metadatos, sin consultar objetos de Storage."""
        self._exigir_dispositivo_autorizado()
        return self._consultar("capturas", "id_captura,fecha_observacion", limite=limite)

    def comprobar_revisiones(self) -> Literal["sin_filas", "lectura_denegada"]:
        """Comprueba si el dispositivo puede ver alguna revisión."""
        self._exigir_dispositivo_autorizado()
        try:
            filas = self._consultar("revisiones", "id_revision", limite=1, filtrar_dispositivo=False)
        except ErrorSupabase as error:
            if error.codigo == "permiso_denegado":
                return "lectura_denegada"
            raise
        if filas:
            raise ErrorSupabase("revisiones_visibles", "La cuenta del dispositivo puede ver revisiones.")
        return "sin_filas"

    @staticmethod
    def preparar_evento(evento: EventoAnimal | Mapping[str, Any], id_dispositivo: str) -> EventoPreparado:
        """Valida un evento confirmado y cerrado, y crea su fila sin datos personales."""
        original = evento.a_dict() if isinstance(evento, EventoAnimal) else _objeto(evento, "evento")
        if original.get("confirmado") is not True or original.get("estado") != "cerrado":
            raise ErrorEnvio("evento_no_finalizado", "Solo se admiten eventos confirmados y cerrados.")
        dispositivo = _texto_patron(id_dispositivo, "DEVICE_ID", _PATRON_DISPOSITIVO)
        fuente = _texto_patron(original.get("id_fuente"), "id_fuente", r"[^/\\:\x00-\x1f\x7f]+")
        if not fuente.strip():
            raise ErrorEnvio("datos_invalidos", "id_fuente debe identificar el origen del evento.")
        especie = _texto_patron(original.get("especie_predominante"), "especie_predominante", r"[a-z][a-z0-9_]*")
        if especie in ("person", "persona"):
            raise ErrorEnvio("datos_invalidos", "El evento debe corresponder a un animal.")
        categoria = _valor(original.get("categoria"), "categoria", _CATEGORIAS)
        revision = _valor(original.get("estado_revision"), "estado_revision", _REVISIONES)
        promedio = _numero(original.get("confianza_promedio"), "confianza_promedio", 1)
        maxima = _numero(original.get("confianza_maxima"), "confianza_maxima", 1)
        if promedio > maxima + 1e-12 or (categoria == "otra_especie" and revision != "revision_humana"):
            raise ErrorEnvio("datos_invalidos", "Las confianzas o el estado de revisión del evento son incoherentes.")
        inicio = _fecha(original.get("fecha_primera_observacion"), "fecha_primera_observacion")
        fin = _fecha(original.get("fecha_ultima_observacion"), "fecha_ultima_observacion")
        primera = _numero(original.get("primera_observacion"), "primera_observacion")
        ultima = _numero(original.get("ultima_observacion"), "ultima_observacion")
        if ultima < primera or (inicio is not None and fin is not None and fin < inicio):
            raise ErrorEnvio("datos_invalidos", "El final de la aparición precede a su inicio.")
        presencia = original.get("coincidencia_presencia_humana")
        if presencia is not None and type(presencia) is not bool:
            raise ErrorEnvio("datos_invalidos", "La coincidencia con personas debe ser verdadera, falsa o nula.")
        bloqueo = original.get("ultimo_bloqueo_captura")
        motivo_bloqueo = fecha_bloqueo = tiempo_bloqueo = None
        if bloqueo is not None:
            datos_bloqueo = _objeto(bloqueo, "ultimo_bloqueo_captura")
            motivo_bloqueo = _valor(datos_bloqueo.get("estado_almacenamiento"), "estado del bloqueo", _BLOQUEOS)
            fecha_bloqueo = _fecha(datos_bloqueo.get("fecha_observacion"), "fecha del bloqueo")
            if datos_bloqueo.get("tiempo_observacion") is not None:
                tiempo_bloqueo = _numero(datos_bloqueo["tiempo_observacion"], "tiempo del bloqueo")
        tramo, motivo, captura = (original.get(campo) for campo in ("tramo", "motivo_cierre", "id_captura"))
        observaciones = original.get("observaciones_recientes", ())
        if not isinstance(observaciones, (list, tuple)):
            raise ErrorEnvio("datos_invalidos", "Las observaciones recientes deben ser una lista.")
        fila = MappingProxyType({
            "id_evento": _uuid(original.get("id_evento"), "id_evento"),
            "id_dispositivo": dispositivo, "id_fuente": fuente,
            "tramo": _entero(tramo, "tramo") if tramo is not None else None,
            "especie_predominante": especie, "categoria": categoria,
            "fecha_inicio": inicio.isoformat() if inicio is not None else None,
            "fecha_fin": fin.isoformat() if fin is not None else None,
            "duracion_observada_segundos": _numero(original.get("duracion_observada_segundos"), "duracion"),
            "cantidad_observaciones": _entero(original.get("cantidad_observaciones"), "cantidad_observaciones", 2),
            "confianza_promedio": promedio, "confianza_maxima": maxima, "estado_revision": revision,
            "estado": "cerrado", "confirmado": True,
            "motivo_cierre": _valor(motivo, "motivo_cierre", _MOTIVOS_CIERRE) if motivo is not None else None,
            "coincidencia_presencia_humana": presencia, "ultimo_bloqueo_captura": motivo_bloqueo,
            "fecha_ultimo_bloqueo": fecha_bloqueo.isoformat() if fecha_bloqueo is not None else None,
            "id_captura": _uuid(captura, "id_captura") if captura is not None else None,
        })
        return EventoPreparado(fila, primera, ultima, tuple(_objeto(o, "observacion") for o in observaciones), tiempo_bloqueo)

    @staticmethod
    def preparar_captura(
        captura: Mapping[str, Any], directorio: Path, id_dispositivo: str,
    ) -> CapturaPreparada:
        """Concilia el informe con el registro local y valida las imágenes sin conectarse."""
        captura = _objeto(captura, "captura")
        uuid = _uuid(captura.get("id_captura"), "id_captura")
        dispositivo = _texto_patron(id_dispositivo, "DEVICE_ID", _PATRON_DISPOSITIVO)
        raiz = Path(os.path.abspath(directorio))
        nombre_metadatos = f"{uuid}/metadatos.json"
        rutas = _objeto(captura.get("rutas"), "rutas de captura")
        if rutas.get("metadatos") != nombre_metadatos or rutas.keys() - {"metadatos", "original", "anotada"}:
            raise ErrorEnvio("ruta_no_autorizada", "El informe referencia archivos ajenos al formato de la captura.")
        if captura.get("rutas_recortes", []) != []:
            raise ErrorEnvio("recortes_no_admitidos", "Este envío admite las imágenes original y anotada.")
        if "presencia_humana_detectada" in captura and captura["presencia_humana_detectada"] is not False:
            raise ErrorEnvio("privacidad", "El informe no permite transmitir esta evidencia visual.")

        contenido = _leer_evidencia(raiz, nombre_metadatos, _MAX_METADATOS)
        metadatos = _objeto_json(contenido)
        if _uuid(metadatos.get("id_captura"), "id_captura local") != uuid or metadatos.get("rutas") != rutas:
            raise ErrorEnvio("captura_incoherente", "El informe y el registro local identifican evidencias distintas.")
        if metadatos.get("id_dispositivo") not in (None, dispositivo):
            raise ErrorEnvio("captura_incoherente", "La captura pertenece a otro dispositivo.")
        if (
            metadatos.get("presencia_humana_detectada") is not False
            or metadatos.get("estado_almacenamiento") != "guardada"
            or metadatos.get("motivo_bloqueo") is not None
        ):
            raise ErrorEnvio("privacidad", "Los metadatos locales no permiten transmitir esta evidencia visual.")
        originales = metadatos.get("detecciones")
        if not isinstance(originales, list) or not originales:
            raise ErrorEnvio("privacidad", "La captura carece de detecciones animales verificables.")
        detecciones = tuple(_objeto(d, "deteccion local") for d in originales)
        for deteccion in detecciones:
            especie = deteccion.get("especie")
            if (
                deteccion.get("categoria") not in _CATEGORIAS or not isinstance(especie, str)
                or not re.fullmatch(r"[a-z][a-z0-9_]*", especie) or especie in ("person", "persona")
            ):
                raise ErrorEnvio("privacidad", "La captura contiene una detección humana o incoherente.")
            if deteccion.get("ruta_recorte") is not None:
                raise ErrorEnvio("recortes_no_admitidos", "Este envío admite las imágenes original y anotada.")

        observacion = _fecha(captura.get("fecha_observacion"), "fecha_observacion")
        guardado = _fecha(captura.get("fecha_guardado"), "fecha_guardado")
        if (
            guardado is None or guardado != _fecha(metadatos.get("fecha_hora"), "fecha del registro local")
            or (observacion is not None and guardado < observacion)
        ):
            raise ErrorEnvio("captura_incoherente", "Las fechas del informe y de la captura local son incoherentes.")
        ancho = _entero(metadatos.get("ancho"), "ancho")
        alto = _entero(metadatos.get("alto"), "alto")
        camara = metadatos.get("id_camara")
        fila = {
            "id_captura": uuid, "id_dispositivo": dispositivo,
            "fecha_observacion": observacion.isoformat() if observacion is not None else None,
            "fecha_guardado": guardado.isoformat(),
            "numero_fotograma": _entero(captura.get("numero_fotograma"), "numero_fotograma", maximo=_BIGINT_MAX),
            "tramo": _entero(captura.get("tramo"), "tramo"),
            "id_camara": _texto_patron(camara, "id_camara", _PATRON_DISPOSITIVO) if camara is not None else None,
            "ancho": ancho, "alto": alto, "ruta_original": None, "ruta_anotada": None,
            "cantidad_recortes": 0, "presencia_humana_detectada": False,
        }
        imagenes = []
        for variante in ("original", "anotada"):
            if variante not in rutas:
                continue
            relativa = f"{uuid}/{variante}.png"
            if rutas[variante] != relativa:
                raise ErrorEnvio("ruta_no_autorizada", "Una ruta de imagen no coincide con su captura y variante.")
            png = _leer_evidencia(raiz, relativa, _MAX_PNG)
            _validar_png(png, ancho, alto)
            clave = f"{dispositivo}/{relativa}"
            fila[f"ruta_{variante}"] = clave
            imagenes.append(_ImagenPreparada(relativa, clave, sha256(png).hexdigest()))
        if not imagenes:
            raise ErrorEnvio("archivo_ausente", "El informe no incluye una imagen para esta captura.")
        return CapturaPreparada(
            MappingProxyType(fila), raiz, _numero(captura.get("tiempo_observacion"), "tiempo_observacion"),
            nombre_metadatos, sha256(contenido).hexdigest(), tuple(imagenes), detecciones,
        )

    @staticmethod
    def validar_vinculo(evento: EventoPreparado, captura: CapturaPreparada | None) -> None:
        """Comprueba que la evidencia pertenezca al tramo y a una observación del evento."""
        if captura is None:
            if evento.fila["id_captura"] is not None:
                raise ErrorEnvio("captura_ausente", "Falta la evidencia referenciada por el evento.")
            return
        if (
            any(evento.fila[campo] != captura.fila[campo] for campo in ("id_dispositivo", "id_captura", "tramo"))
            or not evento.primera <= captura.tiempo <= evento.ultima
            or (evento.tiempo_bloqueo is not None and captura.tiempo <= evento.tiempo_bloqueo)
            or not evento.observaciones
        ):
            raise ErrorEnvio("captura_incoherente", "La captura no corresponde al tramo u observaciones del evento.")
        fecha = _fecha(captura.fila["fecha_observacion"], "fecha_observacion")
        for campo in ("fecha_inicio", "fecha_fin"):
            extremo = _fecha(evento.fila[campo], campo)
            if extremo is not None and (fecha is None or (fecha < extremo if campo == "fecha_inicio" else fecha > extremo)):
                raise ErrorEnvio("captura_incoherente", "La fecha de la captura no pertenece a la aparición.")

        # El historial conserva solo las últimas observaciones. Si aún cubre el
        # fotograma, exigir además la detección exacta presente en el registro local.
        primera_reciente = _numero(evento.observaciones[0].get("tiempo_observacion"), "tiempo de observacion")
        if captura.tiempo < primera_reciente and evento.fila["cantidad_observaciones"] > len(evento.observaciones):
            return
        for observacion in evento.observaciones:
            if (
                observacion.get("tiempo_observacion") == captura.tiempo
                and _fecha(observacion.get("fecha_observacion"), "fecha_observacion") == fecha
            ):
                deteccion = _objeto(observacion.get("deteccion"), "deteccion de la observacion")
                campos = ("id_clase", "especie", "confianza", "categoria", "estado_revision", "id_seguimiento")
                caja = deteccion.get("caja_xyxy")
                if isinstance(caja, (list, tuple)) and any(
                    isinstance(local.get("caja_xyxy"), (list, tuple)) and tuple(local["caja_xyxy"]) == tuple(caja)
                    and all(campo in deteccion and campo in local and deteccion[campo] == local[campo] for campo in campos)
                    for local in captura.detecciones
                ):
                    return
        raise ErrorEnvio("captura_incoherente", "No coincide la detección del fotograma con la evidencia local.")

    @staticmethod
    def clasificar_error(error: ErrorSupabase) -> EstadoEnvio:
        """Distingue errores que conviene reintentar de conflictos y rechazos."""
        if isinstance(error, ErrorEnvio):
            return error.estado
        if error.codigo in ("conexion", "sesion", "consulta", "registro", "respuesta_invalida", "cierre"):
            return "fallo_recuperable"
        return "rechazo_permanente"

    def _verificar_registro(self, tabla: str, campo_id: str, esperado: Mapping[str, Any]) -> bool:
        identificador = (campo_id, esperado[campo_id])
        # Solo se verifican las columnas enviadas. fecha_registro la asigna PostgreSQL.
        columnas = ",".join(esperado)
        dobles = tuple((campo, valor) for campo, valor in esperado.items() if campo in _COLUMNAS_DOBLES)
        # PostgreSQL comprueba la igualdad antes de formatear el número para el JSON.
        filas = self._consultar(tabla, columnas, limite=1, identificador=identificador, filtros_dobles=dobles)
        dobles_confirmados = bool(filas)
        if not filas and dobles:
            filas = self._consultar(tabla, columnas, limite=1, identificador=identificador)
        if not filas:
            return False
        recibido = filas[0]
        incompatibles = []
        for campo, valor in esperado.items():
            try:
                actual = _valor_columna(campo, recibido[campo])
                previsto = _valor_columna(campo, valor)
            except (KeyError, ErrorEnvio):
                incompatibles.append(campo)
                continue
            if campo in _COLUMNAS_DOBLES and actual is not None and previsto is not None:
                # Si el filtro conjunto no coincidió, aislar el campo que difiere.
                if not dobles_confirmados and not self._consultar(
                    tabla, campo_id, limite=1, identificador=identificador, filtros_dobles=((campo, valor),),
                ):
                    incompatibles.append(campo)
            elif actual != previsto:
                incompatibles.append(campo)
        if incompatibles:
            raise ErrorEnvio(
                "registro_incompatible",
                f"Ya existe el UUID con campos incompatibles ({', '.join(incompatibles)}).",
                "conflicto", campos_incompatibles=tuple(incompatibles),
            )
        return True

    def _registrar(self, tabla: str, campo_id: str, fila: Mapping[str, Any]) -> None:
        self._sesion_vigente()
        _llamar("registro", lambda: self._cliente.table(tabla).upsert(
            dict(fila), on_conflict=campo_id, ignore_duplicates=True, returning="minimal",
        ).execute())
        if not self._verificar_registro(tabla, campo_id, fila):
            raise ErrorEnvio("registro_no_confirmado", "El registro no quedó visible para confirmar su contenido.",
                             "fallo_recuperable")

    def _confirmar_objeto(self, imagen: _ImagenPreparada, contenido: bytes) -> None:
        existente = self._operar_storage(imagen.clave, None)
        if existente is None:
            self._operar_storage(imagen.clave, contenido)
            existente = self._operar_storage(imagen.clave, None)
        if existente is None:
            raise ErrorEnvio("objeto_no_confirmado", "La imagen aún no está disponible para verificar.",
                             "fallo_recuperable")
        if sha256(existente).hexdigest() != imagen.huella:
            raise ErrorEnvio("objeto_incompatible", "La clave de Storage ya contiene bytes diferentes.", "conflicto")

    def _operar_storage(self, clave: str, contenido: bytes | None) -> bytes | None:
        self._sesion_vigente()
        try:
            bucket = self._cliente.storage.from_(_BUCKET_CAPTURAS)
            if contenido is None:
                descargado = bucket.download(clave)
                if isinstance(descargado, bytes):
                    return descargado
            else:
                respuesta = bucket.upload(clave, contenido, file_options={"upsert": "false", "content-type": "image/png"})
                if respuesta.path == clave and respuesta.full_path == f"{_BUCKET_CAPTURAS}/{clave}":
                    return None
        except StorageApiError as error:
            estado = str(error.status)
            codigo = re.sub(r"[^a-z]", "", str(error.code).lower())
            if contenido is None and (estado == "404" or codigo in ("nosuchkey", "notfound", "objectnotfound")):
                return None
            if contenido is not None and (
                estado == "409" or codigo in ("duplicate", "alreadyexists", "keyalreadyexists", "resourcealreadyexists")
            ):
                return None  # Otro intento creó la clave. El llamador verifica el contenido.
            if estado in ("400", "401", "403", "413", "415"):
                fallo = ErrorEnvio("storage_rechazado", "Storage rechazó la operación o el archivo.")
            else:
                fallo = ErrorEnvio("storage_no_confirmado", "No se pudo confirmar la operación de Storage.",
                                   "fallo_recuperable")
        except Exception:
            fallo = ErrorEnvio("storage_no_confirmado", "No se pudo confirmar la operación de Storage.",
                               "fallo_recuperable")
        else:
            fallo = ErrorEnvio("referencia_no_confirmada", "La respuesta de Storage no confirmó la referencia.",
                               "fallo_recuperable")
        raise fallo

    def enviar_captura(self, captura: CapturaPreparada, *, autorizar_evidencias: bool = False) -> str:
        """Verifica o carga sus objetos, registra la evidencia y confirma su fila."""
        if autorizar_evidencias is not True:
            raise ErrorEnvio("evidencias_no_autorizadas", "Se requiere autorización explícita para las evidencias visuales.")
        self._exigir_dispositivo_autorizado()
        if captura.fila["id_dispositivo"] != self._entorno["DEVICE_ID"]:
            raise ErrorEnvio("captura_incoherente", "La captura pertenece a otro dispositivo.")
        if self._entorno["SUPABASE_STORAGE_BUCKET"] != _BUCKET_CAPTURAS:
            raise ErrorEnvio("bucket_invalido", "El envío de evidencias requiere el bucket privado animal-captures.")
        self._sesion_vigente()
        uuid = captura.fila["id_captura"]
        huella = (captura.fila, captura.imagenes)
        previa = self._capturas_verificadas.get(uuid)
        if previa is not None:
            if previa != huella:
                raise ErrorEnvio("captura_incompatible", "La captura ya verificada tiene datos o imágenes distintos.",
                                 "conflicto")
            return "reutilizada"

        metadatos = _leer_evidencia(captura.directorio, captura.metadatos, _MAX_METADATOS)
        if sha256(metadatos).hexdigest() != captura.huella_metadatos:
            raise ErrorEnvio("archivo_modificado", "Los metadatos cambiaron después de validar la captura.")
        archivos = []
        for imagen in captura.imagenes:
            contenido = _leer_evidencia(captura.directorio, imagen.relativa, _MAX_PNG)
            if sha256(contenido).hexdigest() != imagen.huella:
                raise ErrorEnvio("archivo_modificado", "Una imagen cambió después de validar la captura.")
            archivos.append((imagen, contenido))

        registrada = self._verificar_registro("capturas", "id_captura", captura.fila)
        for imagen, contenido in archivos:
            self._confirmar_objeto(imagen, contenido)
        if not registrada:
            self._registrar("capturas", "id_captura", captura.fila)
        self._capturas_verificadas[uuid] = huella
        return "reutilizada" if registrada else "registrada"

    def enviar_evento(
        self, evento: EventoPreparado, captura: CapturaPreparada | None = None, *,
        autorizar_evidencias: bool = False,
    ) -> dict[str, str | None]:
        """Confirma primero la captura requerida y luego el evento, usando los UUID de origen."""
        self.validar_vinculo(evento, captura)
        if captura is not None and autorizar_evidencias is not True:
            raise ErrorEnvio("evidencias_no_autorizadas", "Se requiere autorización explícita para las evidencias visuales.")
        self._exigir_dispositivo_autorizado()
        if evento.fila["id_dispositivo"] != self._entorno["DEVICE_ID"]:
            raise ErrorEnvio("dispositivo_incorrecto", "El evento pertenece a otro dispositivo.")
        registrado = self._verificar_registro("eventos", "id_evento", evento.fila)
        estado_captura = None
        if captura is not None:
            estado_captura = self.enviar_captura(captura, autorizar_evidencias=autorizar_evidencias)
        if not registrado:
            self._registrar("eventos", "id_evento", evento.fila)
        return {"evento": "reutilizado" if registrado else "registrado", "captura": estado_captura}

    def cerrar_sesion(self) -> None:
        """Cierra esta sesión y libera el transporte HTTP de la instancia."""
        if self._cerrado:
            return
        self._cerrado = True
        self._usuario_id = None
        self._dispositivo_autorizado = False
        self._capturas_verificadas.clear()
        try:
            _llamar("cierre", lambda: self._cliente.auth.sign_out({"scope": "local"}))
        finally:
            _llamar("cierre", self._http.close)
