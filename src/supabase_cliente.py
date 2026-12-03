"""Autenticación del dispositivo y consultas de diagnóstico en Supabase."""

from __future__ import annotations

import re
from collections.abc import Callable
from time import time
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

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

from .config import Configuracion, ErrorConfiguracion, _SUPABASE_REQUERIDAS, _validar_url

_T = TypeVar("_T")
_MENSAJES_OPERACION = {
    "inicializacion": "No se pudo inicializar el SDK de Supabase.",
    "autenticacion": "Supabase no pudo autenticar al dispositivo.",
    "sesion": "Supabase no pudo verificar o renovar la sesión.",
    "consulta": "No se pudo completar la consulta de Supabase.",
    "cierre": "No se pudo confirmar el cierre de la sesión de diagnóstico.",
}


class ErrorSupabase(RuntimeError):
    """Error del cliente con un código estable y un mensaje apto para mostrar."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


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
            fallo = ErrorSupabase("permiso_denegado", "Supabase denegó el permiso de lectura.")
        elif error.code in ("PGRST301", "PGRST302", "PGRST303"):
            fallo = ErrorSupabase("sesion", _MENSAJES_OPERACION["sesion"])
        else:
            fallo = ErrorSupabase(fase, _MENSAJES_OPERACION[fase])
    except Exception:
        fallo = ErrorSupabase(fase, _MENSAJES_OPERACION[fase])
    raise fallo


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
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", entorno["DEVICE_ID"]):
            raise ErrorSupabase("dispositivo_invalido", "DEVICE_ID debe coincidir con el identificador del inventario.")

    def __init__(self, configuracion: Configuracion, *, diagnostico: bool = False) -> None:
        self.validar_configuracion(configuracion, diagnostico=diagnostico)
        self._entorno = configuracion.entorno
        self._usuario_id: str | None = None
        self._dispositivo_autorizado = False
        self._cerrado = False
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
    ) -> list[dict[str, Any]]:
        self._sesion_vigente()
        if type(limite) is not int or limite < 1:
            raise ErrorSupabase("limite_invalido", "El límite de consulta debe ser un entero positivo.")

        def ejecutar() -> Any:
            consulta = self._cliente.table(tabla).select(columnas)
            if filtrar_dispositivo:
                consulta = consulta.eq("id_dispositivo", self._entorno["DEVICE_ID"])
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

    def cerrar_sesion(self) -> None:
        """Cierra esta sesión y libera el transporte HTTP de la instancia."""
        if self._cerrado:
            return
        self._cerrado = True
        self._usuario_id = None
        self._dispositivo_autorizado = False
        try:
            _llamar("cierre", lambda: self._cliente.auth.sign_out({"scope": "local"}))
        finally:
            _llamar("cierre", self._http.close)
